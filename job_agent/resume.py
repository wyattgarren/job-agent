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
        lines.append(
            f"Education: {edu.get('degree')} in {edu.get('field')} - "
            f"{edu.get('institution')} ({edu.get('grad_date')})"
        )

    for exp in resume.get("experience", []):
        lines.append(
            f"Experience: {exp.get('title')} at {exp.get('company')} "
            f"({exp.get('start_date')} to {exp.get('end_date')})"
        )
        for bullet in exp.get("bullets", []):
            lines.append(f"  - {bullet}")

    for cert in resume.get("certifications", []):
        lines.append(f"Certification: {cert}")

    for project in resume.get("projects", []):
        lines.append(f"Project: {project.get('name')}")
        for bullet in project.get("bullets", []):
            lines.append(f"  - {bullet}")

    return "\n".join(lines)
