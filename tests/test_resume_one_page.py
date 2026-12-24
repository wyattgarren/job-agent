"""Tailored resumes must fit on exactly one page (render_pdf.py).

These render real PDFs with WeasyPrint and count pages with pypdf -- no
network or LLM calls.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

from pypdf import PdfReader
from sqlmodel import select

import job_agent.tailor.pipeline as pipeline_module
from job_agent.config import Settings
from job_agent.models import Application, ATSType, Job, JobState
from job_agent.tailor.pipeline import _fit_note
from job_agent.tailor.render_pdf import (
    MAX_SKILLS,
    TRIMMED_KEY,
    ResumeRender,
    _resume_context,
    _trim_once,
    projects_from_content,
    render_resume_pdf,
    render_resume_pdf_one_page,
    skill_groups_from_content,
)
from job_agent.tailor.tailor import ONE_PAGE_GUIDANCE, build_tailor_prompt

LONG_BULLET = (
    "Resolved account access, printer, and connectivity issues for staff and "
    "students, documenting each fix in the ticketing system for the team."
)

MASTER = {
    "contact": {"name": "Wyatt Garren", "email": "w@example.com", "phone": "555-0100", "location": "GA"},
    "education": [
        {
            "institution": "Georgia College",
            "degree": "BBA",
            "field": "MIS",
            "grad_date": "2026-12",
            "gpa": 3.35,
        }
    ],
    "certifications": [{"name": "CompTIA A+", "status": "earned"}],
    "experience": [
        {"company": f"Company {i}", "title": f"Role {i}", "start_date": "2024-01", "end_date": "Present"}
        for i in range(5)
    ],
    "projects": [{"name": "Home Lab", "bullets": ["Built a lab network.", "Wrote a ping script.", "Logged downtime."]}],
}


def _tailored(bullets_per_job: int, jobs: int = 5, skills: int = 20) -> dict:
    # A single skill group preserves the exact same end-of-list trim order
    # as the old flat "skills" list -- see test_trim_order_and_it_only_ever_removes.
    return {
        "summary": "MIS graduate with help desk experience. " * 4,
        "skill_groups": [{"label": "Skills", "skills": [f"Skill {i}" for i in range(skills)]}],
        "experience": [
            {
                "company": f"Company {i}",
                "title": f"Role {i}",
                "bullets": [f"{LONG_BULLET} ({i}.{b})" for b in range(bullets_per_job)],
            }
            for i in range(jobs)
        ],
        "cover_letter": "Dear hiring team.",
    }


def _pdf(path: Path) -> tuple[int, str]:
    reader = PdfReader(str(path))
    return len(reader.pages), "\n".join(p.extract_text() or "" for p in reader.pages)


def _all_skills(content: dict) -> list[str]:
    return [s for g in content["skill_groups"] for s in g["skills"]]


def test_short_resume_is_untouched(tmp_path: Path):
    result = render_resume_pdf_one_page(_tailored(1, jobs=2, skills=5), MASTER, tmp_path / "r.pdf")

    pages, text = _pdf(result.path)
    assert pages == 1
    assert result.layout == "normal"
    assert result.trimmed == []
    assert "GPA 3.35" in text


def test_layout_tightens_before_any_content_is_cut(tmp_path: Path):
    # Just over a page at the normal layout; the compact layout fits it.
    result = render_resume_pdf_one_page(_tailored(3, jobs=4), MASTER, tmp_path / "r.pdf")

    assert result.pages == 1
    assert result.layout in {"compact", "tight"}
    assert result.trimmed == []


def test_long_resume_is_trimmed_to_one_page_and_keeps_education(tmp_path: Path):
    tailored = _tailored(8)
    original = copy.deepcopy(tailored)

    result = render_resume_pdf_one_page(tailored, MASTER, tmp_path / "r.pdf")

    pages, text = _pdf(result.path)
    assert pages == 1
    assert result.fits_one_page
    assert result.trimmed
    # Never trimmed: contact, education with GPA, certifications.
    for kept in ("Wyatt Garren", "Georgia College", "GPA 3.35", "CompTIA A+"):
        assert kept in text
    # The most relevant (first) bullet of the first job survives.
    assert "(0.0)" in text
    # The caller's tailored content isn't mutated (it's what gets stored).
    assert tailored == original


def test_render_resume_pdf_still_returns_the_path(tmp_path: Path):
    path = render_resume_pdf(_tailored(8), MASTER, tmp_path / "r.pdf")
    assert path == tmp_path / "r.pdf"
    assert _pdf(path)[0] == 1


def test_trim_order_and_it_only_ever_removes():
    ctx = _resume_context(_tailored(4, jobs=2, skills=MAX_SKILLS + 2), MASTER)
    before_text = repr(ctx)
    education = copy.deepcopy(ctx["education"])
    certs = list(ctx["certifications"])
    contact = dict(ctx["contact"])

    steps = []
    while (step := _trim_once(ctx)) is not None:
        steps.append(step)
        # Every bullet left is one that was there before (nothing invented).
        for entry in ctx["experience"]:
            for bullet in entry["bullets"]:
                assert bullet in before_text

    # 1. bullets down to 2 per job, later job first on a tie
    assert steps[0] == "a bullet from Role 1, Company 1"
    assert steps[1] == "a bullet from Role 0, Company 0"
    assert steps[:4] == ["a bullet from Role 1, Company 1", "a bullet from Role 0, Company 0"] * 2
    # 2. project bullets down to 1, 3. skills down to the cap
    assert steps[4:6] == ["a bullet from project Home Lab"] * 2
    assert steps[6:8] == [f"skill 'Skill {MAX_SKILLS + 1}'", f"skill 'Skill {MAX_SKILLS}'"]
    # 4. bullets down to 1, 5. projects/jobs (not projects_first: project first), 7. summary
    assert steps[8:10] == ["a bullet from Role 1, Company 1", "a bullet from Role 0, Company 0"]
    assert steps[10:] == ["project Home Lab", "job Role 1, Company 1", "the summary"]

    # What's left: one job with its first bullet, plus everything never trimmed.
    assert [e["title"] for e in ctx["experience"]] == ["Role 0"]
    assert len(ctx["experience"][0]["bullets"]) == 1
    assert ctx["education"] == education
    assert ctx["certifications"] == certs
    assert ctx["contact"] == contact


def test_trim_drops_whole_project_before_whole_job_when_not_projects_first():
    ctx = {
        "summary": "",
        "summary_opening": "",
        "skill_groups": [],
        "experience": [
            {"company": "C1", "title": "T1", "bullets": []},
            {"company": "C2", "title": "T2", "bullets": []},
        ],
        "projects": [{"name": "P1", "bullets": []}],
    }
    step = _trim_once(ctx, projects_first=False)
    assert step == "project P1"
    assert ctx["projects"] == []
    assert len(ctx["experience"]) == 2


def test_trim_drops_whole_job_before_whole_project_when_projects_first():
    ctx = {
        "summary": "",
        "summary_opening": "",
        "skill_groups": [],
        "experience": [
            {"company": "C1", "title": "T1", "bullets": []},
            {"company": "C2", "title": "T2", "bullets": []},
        ],
        "projects": [{"name": "P1", "bullets": []}],
    }
    step = _trim_once(ctx, projects_first=True)
    assert step == "job T2, C2"
    assert len(ctx["experience"]) == 1
    assert len(ctx["projects"]) == 1


def test_trim_pops_skills_across_groups_and_drops_emptied_group():
    ctx = {
        "summary": "x",
        "summary_opening": "",
        "skill_groups": [
            {"label": "A", "skills": [f"a{i}" for i in range(12)]},
            {"label": "B", "skills": ["b0", "b1"]},
        ],
        "experience": [{"company": "C", "title": "T", "bullets": ["one bullet"]}],
        "projects": [],
    }
    step1 = _trim_once(ctx)
    assert step1 == "skill 'b1'"
    assert ctx["skill_groups"][-1] == {"label": "B", "skills": ["b0"]}

    step2 = _trim_once(ctx)
    assert step2 == "skill 'b0'"
    assert len(ctx["skill_groups"]) == 1
    assert ctx["skill_groups"][0]["label"] == "A"


def test_trimming_projects_does_not_touch_master_resume():
    master = copy.deepcopy(MASTER)
    ctx = _resume_context(_tailored(1, jobs=1, skills=1), master)
    while _trim_once(ctx) is not None:
        pass
    assert master == MASTER


def test_fit_note_for_job_history():
    assert _fit_note(ResumeRender(path=Path("r.pdf"), pages=1, layout="normal")) == ""
    trimmed = ResumeRender(path=Path("r.pdf"), pages=1, layout="tight", trimmed=["a", "b"])
    assert _fit_note(trimmed) == "; trimmed 2 item(s) to fit one page"


def test_tailor_prompt_asks_for_one_page():
    prompt = build_tailor_prompt(MASTER, "IT Technician", "Acme", "Help desk role.")
    assert ONE_PAGE_GUIDANCE in prompt
    assert "ONE page" in prompt


def _all_bullets(content: dict) -> list[str]:
    return [b for e in content["experience"] for b in e["bullets"]]


def test_returned_content_matches_what_is_on_the_pdf(tmp_path: Path):
    tailored = _tailored(8)
    result = render_resume_pdf_one_page(tailored, MASTER, tmp_path / "r.pdf")
    _, text = _pdf(result.path)
    flat_text = " ".join(text.split())

    kept = _all_bullets(result.content)
    cut = [b for b in _all_bullets(tailored) if b not in kept]
    assert kept and cut
    for bullet in kept:
        assert bullet.split("(")[-1] in flat_text  # its "(job.bullet)" marker
    for bullet in cut:
        assert bullet.split("(")[-1] not in flat_text
    for skill in _all_skills(result.content):
        assert skill in flat_text
    assert result.content[TRIMMED_KEY] == result.trimmed
    assert result.content["cover_letter"] == tailored["cover_letter"]


def test_untrimmed_content_is_returned_unchanged_apart_from_empty_trim_list(tmp_path: Path):
    tailored = _tailored(1, jobs=2, skills=5)
    result = render_resume_pdf_one_page(tailored, MASTER, tmp_path / "r.pdf")
    expected = {k: v for k, v in tailored.items() if k != "skill_groups"}
    expected["skill_groups"] = skill_groups_from_content(tailored)
    expected["projects"] = projects_from_content(tailored, MASTER)
    expected[TRIMMED_KEY] = []
    assert result.content == expected


def test_re_render_keeps_earlier_trim_notes(tmp_path: Path):
    first = render_resume_pdf_one_page(_tailored(8), MASTER, tmp_path / "r.pdf")
    second = render_resume_pdf_one_page(first.content, MASTER, tmp_path / "r2.pdf")
    assert second.trimmed == []
    assert second.content == first.content


def test_pipeline_saves_the_trimmed_content(session, monkeypatch, tmp_path: Path):
    class FakeReport:
        passed = True
        flags = []

        def to_dict(self):
            return {"passed": True, "flags": []}

    class FakeResult:
        content = _tailored(8)
        report = FakeReport()
        attempts = 1

    monkeypatch.setattr(pipeline_module, "tailor_with_retry", lambda *a, **k: FakeResult())
    monkeypatch.setattr(pipeline_module, "get_llm_client", lambda settings: object())
    monkeypatch.setattr(pipeline_module, "expire_if_dead", lambda *a: False)
    job = Job(
        ats_type=ATSType.GREENHOUSE, company="GitLab", title="IT Support Technician",
        url="https://boards.greenhouse.io/gitlab/jobs/1", description_raw="Help desk.",
        state=JobState.SCORED, score=80,
    )
    session.add(job)
    session.commit()
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    pipeline_module.tailor_job(session, settings, job, master_resume=MASTER)

    app = session.exec(select(Application).where(Application.job_id == job.id)).one()
    saved = json.loads(app.tailored_content_json)
    assert saved[TRIMMED_KEY]
    assert len(_all_bullets(saved)) < len(_all_bullets(FakeResult.content))
    _, text = _pdf(Path(app.resume_pdf_path))
    flat_text = " ".join(text.split())
    for bullet in _all_bullets(saved):
        assert bullet.split("(")[-1] in flat_text


# --- Section order (fixed: Summary -> Education -> Skills -> then
# Projects/Experience per projects_first -> Certifications) ----------------


def test_section_order_projects_first_true_puts_projects_before_experience(tmp_path: Path):
    tailored = _tailored(1, jobs=1, skills=1)
    result = render_resume_pdf_one_page(tailored, MASTER, tmp_path / "r.pdf", projects_first=True)
    _, text = _pdf(result.path)
    summary_i = text.index("MIS graduate")
    education_i = text.index("Georgia College")
    skills_i = text.index("Skill 0")
    projects_i = text.index("Home Lab")
    experience_i = text.index("Company 0")
    certs_i = text.index("CompTIA A+")
    assert summary_i < education_i < skills_i < projects_i < experience_i < certs_i


def test_section_order_projects_first_false_puts_experience_before_projects(tmp_path: Path):
    tailored = _tailored(1, jobs=1, skills=1)
    result = render_resume_pdf_one_page(tailored, MASTER, tmp_path / "r.pdf", projects_first=False)
    _, text = _pdf(result.path)
    summary_i = text.index("MIS graduate")
    education_i = text.index("Georgia College")
    skills_i = text.index("Skill 0")
    experience_i = text.index("Company 0")
    projects_i = text.index("Home Lab")
    certs_i = text.index("CompTIA A+")
    assert summary_i < education_i < skills_i < experience_i < projects_i < certs_i


# --- Backward compatibility: a job tailored before skill_groups/projects
# existed (flat "skills", no "projects" key) still renders and the saved
# content upgrades to the new shape. ----------------------------------------


def test_old_shape_content_renders_without_error(tmp_path: Path):
    old_shape = {
        "summary": "Old shape summary.",
        "skills": ["Python", "SQL"],
        "experience": [{"company": "Company 0", "title": "Role 0", "bullets": ["A bullet."]}],
        "cover_letter": "Hello.",
    }
    result = render_resume_pdf_one_page(old_shape, MASTER, tmp_path / "r.pdf")
    assert result.pages >= 1
    assert result.content["skill_groups"] == [{"label": None, "skills": ["Python", "SQL"]}]
    assert result.content["projects"] == MASTER["projects"]
    assert "skills" not in result.content
