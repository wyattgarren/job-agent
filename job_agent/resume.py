from __future__ import annotations

from datetime import date
from pathlib import Path

import yaml

from job_agent.config import DEFAULT_MASTER_RESUME_PATH


def load_master_resume(path: Path = DEFAULT_MASTER_RESUME_PATH) -> dict:
    resume = yaml.safe_load(path.read_text()) or {}
    skills = resume.get("skills")
    if skills:
        resume["skills"] = [
            {"name": s, "category": None} if isinstance(s, str) else s for s in skills
        ]
    return resume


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


def has_graduated(resume: dict, today: date | None = None) -> bool:
    """True once every education entry's grad_date ("YYYY-MM") has arrived.
    The graduation month itself counts as graduated. A missing or
    unreadable date returns False, so nothing is assumed."""
    today = today or date.today()
    months: list[tuple[int, int]] = []
    for edu in resume.get("education") or []:
        try:
            year, month = str(edu.get("grad_date") or "").split("-")[:2]
            months.append((int(year), int(month)))
        except ValueError:
            return False
    return bool(months) and max(months) <= (today.year, today.month)


def skill_categories(master: dict) -> list[str]:
    """Distinct skill categories from master_resume.yaml, in first-seen
    order. A tailored resume's skill_groups labels must be one of these."""
    seen: list[str] = []
    for s in master.get("skills", []) or []:
        cat = (s.get("category") or "").strip()
        if cat and cat not in seen:
            seen.append(cat)
    return seen


UNCATEGORIZED_SKILLS = "master_resume.yaml skills need categories (see README)"


def has_uncategorized_skills(master: dict) -> bool:
    """True until every skill in master_resume.yaml has a category. Skill
    groups can't be checked before then, so tailoring can't pass."""
    return any(s.get("name") and not s.get("category") for s in master.get("skills", []) or [])


def featured_experience(master: dict, track: str) -> list[dict]:
    """Experience entries marked `always_include_for: [<track>]` in
    master_resume.yaml. They must appear on every resume tailored for that
    track, and the one-page trim never drops them."""
    featured = []
    for exp in master.get("experience", []) or []:
        tracks = exp.get("always_include_for") or []
        if isinstance(tracks, str):
            tracks = [tracks]
        if track.lower() in {str(t).strip().lower() for t in tracks}:
            featured.append(exp)
    return featured


def master_skills_by_category(master: dict) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for s in master.get("skills", []) or []:
        name, cat = s.get("name"), s.get("category")
        if name and cat:
            out.setdefault(cat, []).append(name)
    return out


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
        names = [s.get("name") or "" for s in resume["skills"]]
        lines.append("Skills: " + ", ".join(n for n in names if n))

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
