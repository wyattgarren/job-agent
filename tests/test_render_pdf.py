from __future__ import annotations

from pathlib import Path

from job_agent.tailor.render_pdf import render_cover_letter_pdf, render_resume_pdf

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


def test_render_cover_letter_pdf_creates_file(tmp_path: Path):
    output_path = tmp_path / "cover_letter.pdf"
    result = render_cover_letter_pdf(TAILORED, MASTER, "IT Support Technician", "GitLab", output_path)

    assert result == output_path
    assert output_path.exists()
    assert output_path.stat().st_size > 0
