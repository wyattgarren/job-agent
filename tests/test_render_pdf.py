from __future__ import annotations

import re
from pathlib import Path

from pypdf import PdfReader

from job_agent.tailor.render_pdf import (
    _format_date_range,
    _format_month_year,
    render_cover_letter_pdf,
    render_resume_pdf,
    strip_signoff,
)

_ENTITY_RE = re.compile(r"&[a-zA-Z]+;")

RENDER_MASTER = {
    "contact": {"name": "Wyatt Garren", "email": "w@example.com", "phone": "555-0100", "location": "GA"},
    "experience": [
        {
            "company": "7 Brew Coffee",
            "title": "Shift Lead",
            "location": "Milledgeville, GA",
            "start_date": "2025-04",
            "end_date": "Present",
            "bullets": ["Led a shift of baristas."],
        },
        {
            "company": "Pi Kappa Alpha",
            "title": "Rush Committee Member",
            "location": "Milledgeville, GA",
            "start_date": "",
            "end_date": "",
            "bullets": ["Conducted outreach to prospective members."],
        },
    ],
    "education": [
        {"institution": "Georgia College", "degree": "BBA", "field": "MIS", "grad_date": "2026-12"}
    ],
    "certifications": [{"name": "CompTIA A+", "status": "earned"}],
    "projects": [],
}

RENDER_TAILORED = {
    "summary": "MIS graduate.",
    "skills": ["Active Directory", "Windows Server", "Python"],
    "experience": [
        {"company": "7 Brew Coffee", "title": "Shift Lead", "bullets": ["Led a shift of baristas."]},
        {
            "company": "Pi Kappa Alpha",
            "title": "Rush Committee Member",
            "bullets": ["Conducted outreach to prospective members."],
        },
    ],
    "cover_letter": "Dear hiring team, I'd love to join.",
}


def _extract_text(pdf_path: Path) -> str:
    reader = PdfReader(str(pdf_path))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def test_render_resume_pdf_has_no_entities_formatted_dates_and_no_orphan_dashes(tmp_path: Path):
    output_path = tmp_path / "resume.pdf"
    render_resume_pdf(RENDER_TAILORED, RENDER_MASTER, output_path)

    text = _extract_text(output_path)

    assert not _ENTITY_RE.search(text), f"found an unescaped HTML entity in: {text!r}"
    assert "Apr 2025" in text
    assert "2025-04" not in text
    assert "Present" in text
    assert "Dec 2026" in text
    assert "2026-12" not in text
    # Exactly one date-range dash (Apr 2025 - Present) -- Pi Kappa Alpha's
    # blank/blank dates must not render a second, orphaned dash.
    assert text.count("–") == 1

MASTER = {
    "contact": {"name": "Wyatt Garren", "email": "w@example.com", "phone": "555-0100", "location": "GA"},
    "experience": [
        {
            "company": "Acme Corp",
            "title": "IT Support Intern",
            "location": "Milledgeville, GA",
            "start_date": "2025-05",
            "end_date": "2025-08",
            "bullets": ["original bullet"],
        }
    ],
    "education": [{"institution": "Georgia College", "degree": "BBA", "field": "MIS", "grad_date": "2026-12"}],
    "certifications": [{"name": "CompTIA A+", "status": "coursework"}],
    "projects": [],
}

TAILORED = {
    "summary": "MIS graduate.",
    "skills": ["Active Directory"],
    "experience": [
        {"company": "Acme Corp", "title": "IT Support Intern", "bullets": ["tailored bullet"]}
    ],
    "cover_letter": "Dear hiring team, I'd love to join.",
}


def test_render_resume_pdf_creates_file_with_merged_dates(tmp_path: Path):
    output_path = tmp_path / "resume.pdf"
    result = render_resume_pdf(TAILORED, MASTER, output_path)

    assert result == output_path
    assert output_path.exists()
    assert output_path.stat().st_size > 0


def test_format_month_year_parses_yyyy_mm():
    assert _format_month_year("2025-04") == "Apr 2025"
    assert _format_month_year("2026-12") == "Dec 2026"


def test_format_month_year_passes_through_present_unchanged():
    assert _format_month_year("Present") == "Present"


def test_format_month_year_blank_is_empty_string():
    assert _format_month_year("") == ""
    assert _format_month_year(None) == ""


def test_format_date_range_both_present():
    assert _format_date_range("2025-04", "Present") == "Apr 2025 – Present"
    assert _format_date_range("2025-05", "2025-08") == "May 2025 – Aug 2025"


def test_format_date_range_both_blank_is_empty():
    assert _format_date_range("", "") == ""
    assert _format_date_range(None, None) == ""


def test_format_date_range_missing_end_shows_start_only_never_fabricates_present():
    assert _format_date_range("2025-04", "") == "Apr 2025"


def test_format_date_range_missing_start_shows_end_only():
    assert _format_date_range("", "2025-08") == "Aug 2025"


def test_render_cover_letter_pdf_creates_file(tmp_path: Path):
    output_path = tmp_path / "cover_letter.pdf"
    result = render_cover_letter_pdf(TAILORED, MASTER, "IT Support Technician", "GitLab", output_path)

    assert result == output_path
    assert output_path.exists()
    assert output_path.stat().st_size > 0


# --- Cover letter sign-off: the template appends its own "Sincerely,
# {{ contact.name }}" -- strip_signoff removes a duplicate one the LLM
# left in the body, without ever touching mid-paragraph text. -------------


def test_strip_signoff_removes_trailing_sincerely_and_name():
    body = "I would be a strong fit for this role.\n\nSincerely,\nWyatt Garren"
    assert strip_signoff(body, "Wyatt Garren") == "I would be a strong fit for this role."


def test_strip_signoff_leaves_body_with_no_signoff_unchanged():
    body = "I would be a strong fit for this role."
    assert strip_signoff(body, "Wyatt Garren") == body


def test_strip_signoff_does_not_touch_mid_paragraph_thank_you():
    body = "Thank you for your time and consideration; I look forward to hearing from you."
    assert strip_signoff(body, "Wyatt Garren") == body


def test_strip_signoff_handles_other_closing_words_and_bare_name():
    assert strip_signoff("Great fit.\n\nBest regards,\nWyatt Garren", "Wyatt Garren") == "Great fit."
    assert strip_signoff("Great fit.\n\nRegards,", "Wyatt Garren") == "Great fit."
    assert strip_signoff("Great fit.\n\nWyatt Garren", "Wyatt Garren") == "Great fit."


def test_render_cover_letter_pdf_strips_duplicate_signoff(tmp_path: Path):
    content = {**TAILORED, "cover_letter": "I would be a strong fit for this role.\n\nSincerely,\nWyatt Garren"}
    output_path = tmp_path / "cover_letter.pdf"
    render_cover_letter_pdf(content, MASTER, "IT Support Technician", "GitLab", output_path)

    text = _extract_text(output_path)
    assert text.count("Sincerely") == 1


def test_skill_groups_are_spaced_like_a_list_not_like_paragraphs(tmp_path: Path):
    """Regression: skill groups had the default 1em paragraph margins, which
    left a blank line's worth of space between them."""
    content = {
        **RENDER_TAILORED,
        "skill_groups": [
            {"label": "Support", "skills": ["Customer service"]},
            {"label": "Systems", "skills": ["Windows"]},
            {"label": "Networking", "skills": ["DNS"]},
        ],
    }
    output_path = tmp_path / "resume.pdf"
    render_resume_pdf(content, RENDER_MASTER, output_path)

    baselines: dict[str, float] = {}

    def record(text, cm, tm, font, size):
        for label in ("Support:", "Systems:", "Networking:"):
            if label in text:
                # tm is relative to cm (WeasyPrint flips and scales the page).
                baselines[label] = tm[4] * cm[1] + tm[5] * cm[3] + cm[5]

    PdfReader(str(output_path)).pages[0].extract_text(visitor_text=record)

    gaps = [
        abs(baselines["Support:"] - baselines["Systems:"]),
        abs(baselines["Systems:"] - baselines["Networking:"]),
    ]
    # 10.5pt text: a single line plus a small gap, well under two lines.
    assert all(10 < gap < 18 for gap in gaps), gaps
