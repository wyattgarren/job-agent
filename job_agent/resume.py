from __future__ import annotations

from pathlib import Path

import yaml

from job_agent.config import DEFAULT_MASTER_RESUME_PATH


def load_master_resume(path: Path = DEFAULT_MASTER_RESUME_PATH) -> dict:
    return yaml.safe_load(path.read_text()) or {}


def summary_opening(resume: dict) -> str:
    """The fixed opening every tailored summary must start with, word for
    word. The tailoring LLM only rewrites what comes after it.

    Uses `summary_opening` from master_resume.yaml if set; otherwise it's
    the master summary up to the word "seeking" (e.g. "College graduate
    with a BBA in ... (Georgia College & State University, December
    2026)"). Returns "" when neither gives an opening, so nothing is
    enforced."""
    explicit = " ".join(str(resume.get("summary_opening") or "").split())
    if explicit:
        return explicit
    summary = " ".join(str(resume.get("summary") or "").split())
    head, sep, _ = summary.partition(" seeking ")
    return head.strip() if sep else ""


def education_honors(edu: dict) -> list[str]:
    """An education entry's honors lines (e.g. a test-score percentile).
    These always print under Education and are never cut to fit one page."""
    honors = edu.get("honors") or []
    if isinstance(honors, str):
        honors = [honors]
    return [str(h).strip() for h in honors if str(h).strip()]


def summarize_master_resume(resume: dict) -> str:
    lines: list[str] = []

    if resume.get("summary"):
        lines.append(f"Summary: {resume['summary'].strip()}")

    if resume.get("skills"):
        lines.append("Skills: " + ", ".join(resume["skills"]))

    for edu in resume.get("education", []):
        gpa_part = f", {edu['gpa']} GPA" if edu.get("gpa") is not None else ""
        lines.append(
            f"Education: {edu.get('degree')} in {edu.get('field')} - "
            f"{edu.get('institution')} ({edu.get('grad_date')}){gpa_part}"
        )
        for honor in education_honors(edu):
            lines.append(f"  - {honor}")

    for exp in resume.get("experience", []):
        dates = f" ({exp['start_date']} to {exp['end_date']})" if exp.get("start_date") else ""
        lines.append(f"Experience: {exp.get('title')} at {exp.get('company')}{dates}")
        for bullet in exp.get("bullets", []):
            lines.append(f"  - {bullet}")

    for cert in resume.get("certifications", []):
        status = cert.get("status", "")
        suffix = "" if status == "earned" else f" ({status.replace('_', ' ')}, not yet certified)"
        lines.append(f"Certification: {cert.get('name')}{suffix}")

    for project in resume.get("projects", []):
        lines.append(f"Project: {project.get('name')}")
        for bullet in project.get("bullets", []):
            lines.append(f"  - {bullet}")

    return "\n".join(lines)
