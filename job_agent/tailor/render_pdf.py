from __future__ import annotations

import copy
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from job_agent.resume import education_honors, summary_opening

if sys.platform == "darwin":
    # WeasyPrint's cffi dlopen can't find Homebrew's glib/pango/cairo
    # .dylibs on macOS unless they're on DYLD_LIBRARY_PATH -- set it before
    # importing weasyprint so this works without the caller remembering to
    # export it manually.
    for _prefix in ("/opt/homebrew/lib", "/usr/local/lib"):
        if os.path.isdir(_prefix) and _prefix not in os.environ.get("DYLD_LIBRARY_PATH", ""):
            existing = os.environ.get("DYLD_LIBRARY_PATH", "")
            os.environ["DYLD_LIBRARY_PATH"] = f"{_prefix}:{existing}" if existing else _prefix

from weasyprint import HTML

logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).parent / "templates"

_env = Environment(
    loader=FileSystemLoader(TEMPLATES_DIR),
    autoescape=select_autoescape(["html", "jinja"]),
)


def _format_month_year(value: str | None) -> str:
    """"2025-04" -> "Apr 2025". Falls back to the raw value for anything
    that doesn't parse as YYYY-MM -- covers the literal "Present" marker
    the real master resume already uses for current roles (there's no
    separate boolean "current" field; "Present" typed into end_date is
    the existing convention)."""
    if not value:
        return ""
    value = value.strip()
    try:
        return datetime.strptime(value, "%Y-%m").strftime("%b %Y")
    except ValueError:
        return value


def _format_date_range(start_date: str | None, end_date: str | None) -> str:
    start = _format_month_year(start_date)
    end = _format_month_year(end_date)
    if not start and not end:
        return ""
    if not end:
        return start
    if not start:
        return end
    return f"{start} – {end}"


def _merge_experience(tailored_experience: list[dict], master_experience: list[dict]) -> list[dict]:
    master_by_key = {
        (e.get("company"), e.get("title")): e for e in master_experience
    }
    merged = []
    for exp in tailored_experience:
        master_entry = master_by_key.get((exp.get("company"), exp.get("title")), {})
        merged.append(
            {
                "company": exp.get("company"),
                "title": exp.get("title"),
                "location": master_entry.get("location"),
                "date_range": _format_date_range(
                    master_entry.get("start_date"), master_entry.get("end_date")
                ),
                "bullets": exp.get("bullets", []),
            }
        )
    return merged


def _format_education(education: list[dict]) -> list[dict]:
    formatted = []
    for edu in education:
        entry = dict(edu)
        entry["grad_date"] = _format_month_year(edu.get("grad_date"))
        entry["honors"] = education_honors(edu)
        formatted.append(entry)
    return formatted


def _format_certifications(certifications: list[dict]) -> list[str]:
    labels = {"coursework": "Coursework", "in_progress": "In Progress"}
    formatted = []
    for cert in certifications:
        status = cert.get("status", "earned")
        suffix = f" ({labels[status]})" if status in labels else ""
        formatted.append(f"{cert.get('name')}{suffix}")
    return formatted


# --- One-page resumes -------------------------------------------------------
#
# Every tailored resume must fit on exactly one page. The tailoring prompt
# asks for that, but an LLM can't count pages, so after rendering we check
# the real page count and, if it runs over, shrink it with plain Python
# (no extra LLM call). Every step only REMOVES content or tightens the
# layout -- nothing is ever added or reworded, so the no-fabrication
# validator's verdict still holds. Contact info, education (with GPA and
# honors lines like a test-score percentile) and certifications are never
# trimmed: _trim_once below has no step that touches them.

# Layout levels, tried in order before any content is cut.
LAYOUTS = [
    {"name": "normal", "margin": "0.6in", "font": "10.5pt", "h2_gap": "12pt", "entry_gap": "8pt"},
    {"name": "compact", "margin": "0.5in", "font": "10pt", "h2_gap": "9pt", "entry_gap": "6pt"},
    {"name": "tight", "margin": "0.45in", "font": "9.5pt", "h2_gap": "7pt", "entry_gap": "4pt"},
]

# Trim limits: keep at least this many bullets per job while trimming the
# first pass, and cap the skills line at this many entries.
SOFT_MIN_BULLETS = 2
MAX_SKILLS = 12


@dataclass
class ResumeRender:
    path: Path
    pages: int
    layout: str
    trimmed: list[str] = field(default_factory=list)
    # The tailored content as it actually appears on the PDF (after any
    # trimming). Callers save this, so the dashboard's diff and Edit form
    # never show bullets/skills/jobs the PDF doesn't contain.
    content: dict = field(default_factory=dict)

    @property
    def fits_one_page(self) -> bool:
        return self.pages <= 1


def _resume_context(tailored_content: dict, master_resume: dict) -> dict:
    return {
        "contact": master_resume.get("contact", {}),
        "summary": tailored_content.get("summary", ""),
        # Fixed opening the summary is cut back to (never below) when trimming.
        "summary_opening": summary_opening(master_resume),
        "skills": list(tailored_content.get("skills", [])),
        "experience": _merge_experience(
            tailored_content.get("experience", []), master_resume.get("experience", [])
        ),
        "education": _format_education(master_resume.get("education", []) or []),
        "certifications": _format_certifications(master_resume.get("certifications", []) or []),
        "projects": copy.deepcopy(master_resume.get("projects", []) or []),
    }


def _trim_once(ctx: dict) -> str | None:
    """Remove the single lowest-priority item from ctx, in place, and say
    what was removed. Returns None when nothing more can be cut.

    The tailoring prompt puts the most relevant jobs and bullets first, so
    "lowest priority" means "last": the last bullet of the job with the
    most bullets, then project extras, then skills at the end of the line,
    and so on. Order of steps:
      1. bullets down to SOFT_MIN_BULLETS per job
      2. project bullets down to 1 per project
      3. skills down to MAX_SKILLS
      4. bullets down to 1 per job
      5. whole projects, last first
      6. whole jobs, last first (always keep at least one)
      7. the summary, cut back to its fixed opening (resume.summary_opening),
         or removed if the master resume has no fixed opening
    """
    experience = ctx["experience"]
    projects = ctx["projects"]

    def drop_bullet(min_bullets: int) -> str | None:
        candidates = [e for e in experience if len(e["bullets"]) > min_bullets]
        if not candidates:
            return None
        # Most bullets first; on a tie, the job listed later (less relevant).
        most = max(len(e["bullets"]) for e in candidates)
        entry = [e for e in candidates if len(e["bullets"]) == most][-1]
        entry["bullets"] = entry["bullets"][:-1]
        return f"a bullet from {entry['title']}, {entry['company']}"

    step = drop_bullet(SOFT_MIN_BULLETS)
    if step:
        return step

    for project in reversed(projects):
        if len(project.get("bullets") or []) > 1:
            project["bullets"] = project["bullets"][:-1]
            return f"a bullet from project {project.get('name')}"

    if len(ctx["skills"]) > MAX_SKILLS:
        removed = ctx["skills"].pop()
        return f"skill {removed!r}"

    step = drop_bullet(1)
    if step:
        return step

    if projects:
        removed = projects.pop()
        return f"project {removed.get('name')}"

    if len(experience) > 1:
        removed = experience.pop()
        return f"job {removed['title']}, {removed['company']}"

    opening = ctx.get("summary_opening") or ""
    if ctx["summary"] and " ".join(ctx["summary"].split()) != opening:
        # The fixed opening always stays; only the tailored part goes.
        ctx["summary"] = opening
        return "the summary after its opening" if opening else "the summary"

    return None


TRIMMED_KEY = "trimmed_to_fit"


def _content_after_trim(tailored_content: dict, ctx: dict, trimmed: list[str]) -> dict:
    """Copy of tailored_content with summary, skills and experience bullets
    matching what was rendered. Each new trim step is appended to
    TRIMMED_KEY, which the job page shows as "Cut to fit one page"."""
    content = copy.deepcopy(tailored_content)
    content["summary"] = ctx["summary"]
    content["skills"] = list(ctx["skills"])
    content["experience"] = [
        {"company": e["company"], "title": e["title"], "bullets": list(e["bullets"])}
        for e in ctx["experience"]
    ]
    content[TRIMMED_KEY] = list(tailored_content.get(TRIMMED_KEY, [])) + trimmed
    return content


def _render_resume_document(ctx: dict, layout: dict):
    template = _env.get_template("resume.html.jinja")
    html = template.render(layout=layout, **ctx)
    return HTML(string=html).render()


def render_resume_pdf_one_page(
    tailored_content: dict, master_resume: dict, output_path: Path
) -> ResumeRender:
    """Render the resume, shrinking it until it fits on one page.

    Tightens the layout first (no content lost), then trims the
    lowest-priority content one item at a time at the tightest layout.
    If it still can't fit (only contact, education, certs and one bullet
    left), it writes the shortest version and logs a warning.
    """
    ctx = _resume_context(tailored_content, master_resume)
    trimmed: list[str] = []

    doc = None
    for layout in LAYOUTS:
        doc = _render_resume_document(ctx, layout)
        if len(doc.pages) <= 1:
            break
    else:
        # Still too long at the tightest layout: cut content.
        while len(doc.pages) > 1:
            step = _trim_once(ctx)
            if step is None:
                logger.warning(
                    "Resume still %d pages after trimming everything allowed: %s",
                    len(doc.pages),
                    output_path,
                )
                break
            trimmed.append(step)
            doc = _render_resume_document(ctx, layout)

    if trimmed:
        logger.info("Trimmed resume to fit one page (%s): removed %s", output_path, "; ".join(trimmed))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc.write_pdf(str(output_path))
    return ResumeRender(
        path=output_path,
        pages=len(doc.pages),
        layout=layout["name"],
        trimmed=trimmed,
        content=_content_after_trim(tailored_content, ctx, trimmed),
    )


def render_resume_pdf(tailored_content: dict, master_resume: dict, output_path: Path) -> Path:
    """Render the one-page resume and return its path (see
    render_resume_pdf_one_page for what gets trimmed)."""
    return render_resume_pdf_one_page(tailored_content, master_resume, output_path).path


def render_cover_letter_pdf(
    tailored_content: dict, master_resume: dict, job_title: str, job_company: str, output_path: Path
) -> Path:
    template = _env.get_template("cover_letter.html.jinja")
    html = template.render(
        contact=master_resume.get("contact", {}),
        body=tailored_content.get("cover_letter", ""),
        job_title=job_title,
        job_company=job_company,
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    HTML(string=html).write_pdf(str(output_path))
    return output_path
