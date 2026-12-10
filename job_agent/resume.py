from __future__ import annotations

from pathlib import Path

import yaml

from job_agent.config import DEFAULT_MASTER_RESUME_PATH


def load_master_resume(path: Path = DEFAULT_MASTER_RESUME_PATH) -> dict:
    return yaml.safe_load(path.read_text()) or {}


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
