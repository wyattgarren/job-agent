from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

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


def render_resume_pdf(tailored_content: dict, master_resume: dict, output_path: Path) -> Path:
    template = _env.get_template("resume.html.jinja")
    html = template.render(
        contact=master_resume.get("contact", {}),
        summary=tailored_content.get("summary", ""),
        skills=tailored_content.get("skills", []),
        experience=_merge_experience(
            tailored_content.get("experience", []), master_resume.get("experience", [])
        ),
        education=_format_education(master_resume.get("education", []) or []),
        certifications=_format_certifications(master_resume.get("certifications", []) or []),
        projects=master_resume.get("projects", []),
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    HTML(string=html).write_pdf(str(output_path))
    return output_path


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
