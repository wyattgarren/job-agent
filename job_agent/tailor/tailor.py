from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass

from job_agent.llm.base import LLMClient, LLMError
from job_agent.models import JobTrack
from job_agent.resume import featured_experience, has_graduated, summary_opening
from job_agent.tailor.validator import (
    ValidationReport,
    normalize,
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
        "skill_groups": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "label": {"type": "string"},
                    "skills": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["label", "skills"],
            },
        },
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
        "projects": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "bullets": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["name", "bullets"],
            },
        },
        "cover_letter": {
            "type": "string",
            "description": (
                "Body paragraphs only -- no greeting line, no sign-off, "
                "no name at the end. The template adds those."
            ),
        },
    },
    "required": ["summary", "skill_groups", "experience", "projects", "cover_letter"],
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


# Same idea for AI-track jobs. Project bullets are always copied word for
# word, so this steers which projects lead, plus the summary, skills,
# experience bullets and cover letter.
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

# The controls and networks trial has no resume strategy of its own yet, only this
# honesty note.
OT_EMPHASIS = (
    "This is a CONTROLS, OPERATIONAL TECHNOLOGY or HANDS-ON NETWORK role. "
    "Lead with the master resume's real networking, Windows, "
    "troubleshooting and documentation content, and its real outdoor, crew "
    "or jobsite work when the job is in the field. Do NOT imply hands-on experience with electrical work, wiring, "
    "HVAC, PLCs, SCADA, building automation, fiber, cable installation or "
    "data centers unless the master resume itself shows it. The cover "
    "letter should be honest about being new to that work: say it plainly, "
    "for example \"I am new to fiber work\", and never list that work among "
    "past duties.\n\n"
)

TRACK_EMPHASIS = {
    JobTrack.SALES: SALES_EMPHASIS,
    JobTrack.AI: AI_EMPHASIS,
    JobTrack.OT: OT_EMPHASIS,
}


def track_emphasis(track: JobTrack, master_resume: dict) -> str:
    """The track's emphasis note, plus the jobs the master resume marks as
    always_include_for this track."""
    emphasis = TRACK_EMPHASIS.get(track, "")
    featured = featured_experience(master_resume, track.value)
    if not featured:
        return emphasis
    names = "; ".join(f"{e.get('title')} at {e.get('company')}" for e in featured)
    return emphasis + (
        f"ALWAYS include these experience entries: {names}. Place them "
        "above entries that are less relevant to this role, and draw on "
        "them in the summary or cover letter where they genuinely support "
        "the application. Describe only what their master resume bullets "
        "say: do not add duties, skills or results to them.\n\n"
    )


def ensure_featured_experience(content: dict, master_resume: dict, track: JobTrack) -> dict:
    """Guarantee the always_include_for jobs are on the resume even if the
    model left them out. A missing job is added right after the lead entry
    with its master bullets copied word for word, so nothing is invented."""
    experience = [dict(e) for e in content.get("experience", []) or []]
    by_key = {(normalize(e.get("company") or ""), normalize(e.get("title") or "")): e for e in experience}
    position = 1
    for master_entry in featured_experience(master_resume, track.value):
        key = (normalize(master_entry.get("company") or ""), normalize(master_entry.get("title") or ""))
        bullets = list(master_entry.get("bullets", []) or [])
        existing = by_key.get(key)
        if existing is not None:
            existing["bullets"] = existing.get("bullets") or bullets
            continue
        experience.insert(
            position,
            {"company": master_entry.get("company"), "title": master_entry.get("title"), "bullets": bullets},
        )
        position += 1
    return {**content, "experience": experience}


def leads_with_projects(track: JobTrack) -> bool:
    """Whether Projects go above Experience on the resume. True for IT and
    AI jobs, where the hands-on work is in the projects. Sales jobs keep
    Experience first, since customer-facing work is the stronger asset."""
    return track != JobTrack.SALES


# The resume must fit on one page (Wyatt is a new graduate). render_pdf.py
# checks the real page count and trims from the END of each list if it runs
# over, so asking for most-relevant-first keeps the right content.
ONE_PAGE_GUIDANCE = (
    "The resume must fit on ONE page. Keep the summary to 2-3 sentences, "
    "use at most 4 bullets per experience entry, at most 2 projects with "
    "up to 3 bullets each, and at most 12 skills total across all skill "
    "groups, and leave out experience entries that don't help for this "
    "job. Put the most relevant experience entries, projects, and bullets "
    "first within each: if the page still runs over, items at the end are "
    "cut automatically.\n\n"
)

# Bullet style and single-role targeting: applies to the summary, cover
# letter, and experience bullets. Project bullets are the opposite --
# copied verbatim, never reworded -- so the fixed AI-assistance labels in
# master_resume.yaml survive unchanged (see check_project_bullets_verbatim).
BULLET_STYLE_GUIDANCE = (
    "Target only the ONE role described below -- the JOB TITLE and JOB "
    "DESCRIPTION given -- in the summary and cover letter; don't hedge "
    "across multiple possible roles or restate the posting's full "
    "responsibilities list. Every experience bullet must be a short, "
    "single sentence that starts with a strong action verb (e.g. "
    "\"Resolved\", \"Configured\", \"Automated\") and cuts trivial or "
    "redundant detail -- you may reword a master bullet down to its most "
    "relevant clause. Project bullets are different: copy them EXACTLY, "
    "word for word, from the master resume (including any AI-assistance "
    "labels like \"built with AI assistance\") -- you may only choose "
    "which ones to include and in what order, never reword them.\n\n"
)

SKILL_GROUPS_GUIDANCE = (
    "Return `skill_groups` as 4 or 5 groups, each `{label, skills}`. Use "
    "ONLY the category labels already present in the master resume's "
    "skills list below, and keep every skill under its real category -- "
    "never invent a new category name or move a skill to a different one. "
    "Within and across groups, put skills that match this job's posting "
    "first. You may drop a group entirely if nothing in it is relevant, "
    "as long as at least 4 groups remain. Never add a skill just because "
    "the posting asks for it, and never include filler phrases (e.g. "
    "\"Networking fundamentals\").\n\n"
)

PROJECTS_GUIDANCE = (
    "Return `projects`: choose which of the master resume's projects to "
    "include and in what order, and for each, which of its bullets to "
    "include and in what order. Put the single most relevant project to "
    "this job first and give it the most bullets. Copy each project's "
    "`name` and each bullet exactly, word for word, from the master "
    "resume -- selection and reordering only, never rewording.\n\n"
)

COVER_LETTER_BODY_GUIDANCE = (
    "The `cover_letter` field is body paragraphs only: no greeting line, "
    "no sign-off, and no name at the end -- the template adds those.\n\n"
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


GRADUATED_GUIDANCE = (
    "The candidate has ALREADY graduated: the degree is finished. In the "
    "summary and cover letter, always write about it in the past tense (for "
    "example, \"I graduated from ... with a ...\" or \"I earned my ...\"). "
    "Never call the candidate a student or degree candidate, and never say "
    "they are completing, finishing or working toward the degree, or will "
    "graduate.\n\n"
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
        "Likewise your `projects` entries must use the exact same `name` "
        "as a master resume project, and every bullet in them must be "
        "copied exactly from that project's master bullets. "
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
        + BULLET_STYLE_GUIDANCE
        + SKILL_GROUPS_GUIDANCE
        + PROJECTS_GUIDANCE
        + COVER_LETTER_BODY_GUIDANCE
        + (GRADUATED_GUIDANCE if has_graduated(master_resume) else "")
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
    "trade_claim": (
        "reads as trade or data center experience the master resume doesn't show; remove it, or say "
        "plainly that the candidate is new to it"
    ),
    "summary_opening": "the summary must start with exactly this text, word for word",
    "graduation_tense": "the candidate has already graduated; say the degree is finished, in the past tense",
    "skill_group_count": "skill_groups must have 4 or 5 groups",
    "skill_group_label": "a skill-group label that isn't one of the master resume's real skill categories",
    "skill_group_membership": "a skill placed under a category that isn't its real category in the master resume",
    "skill_filler": "a filler skill phrase that must be left out (e.g. \"Networking fundamentals\")",
    "project_identity": "a project name that doesn't exactly match a master resume project",
    "project_bullet": "a project bullet that isn't copied word for word from that project's master resume bullets",
    "master_data": "master_resume.yaml needs real skill categories before skill_groups can be validated",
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
        "skill, use the master resume's exact spelling and real category; for a "
        "project bullet, copy it exactly, word for word, from that project in "
        "the master resume -- selection/order only, no rewording). Keep "
        "everything else unchanged and don't introduce any new names or numbers."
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

