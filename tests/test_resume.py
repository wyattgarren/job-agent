from __future__ import annotations

from job_agent.config import PROJECT_ROOT
from job_agent.llm.prompts import build_score_prompt
from job_agent.resume import (
    load_master_resume,
    master_skills_by_category,
    skill_categories,
    summarize_master_resume,
)

EXAMPLE_RESUME_PATH = PROJECT_ROOT / "data" / "master_resume.example.yaml"


def test_summarize_master_resume_includes_gpa():
    resume = {
        "education": [
            {
                "institution": "Example University",
                "degree": "BBA",
                "field": "Management Information Systems",
                "grad_date": "2026-12",
                "gpa": 3.35,
            }
        ]
    }

    assert "3.35" in summarize_master_resume(resume)


def test_scoring_prompt_from_example_master_resume_contains_gpa():
    # data/master_resume.yaml is gitignored (it's the real, private resume),
    # so a test asserting against it would fail on a fresh clone or for any
    # other contributor. data/master_resume.example.yaml is the committed
    # stand-in and has gpa: 3.4 -- this is the end-to-end regression test
    # for the bug where summarize_master_resume silently dropped GPA before
    # it ever reached the scoring prompt.
    resume = load_master_resume(path=EXAMPLE_RESUME_PATH)
    resume_summary = summarize_master_resume(resume)

    prompt = build_score_prompt(resume_summary, "IT Specialist", "Some Agency", "Some job description")

    assert "3.4" in prompt


def test_example_master_resume_has_four_or_five_skill_categories():
    resume = load_master_resume(path=EXAMPLE_RESUME_PATH)
    categories = skill_categories(resume)
    assert 4 <= len(categories) <= 5, categories


def test_summarize_master_resume_includes_skill_names_from_categorized_skills():
    resume = {
        "skills": [
            {"name": "Active Directory", "category": "Systems"},
            {"name": "Python", "category": "Scripting and tools"},
        ]
    }
    summary = summarize_master_resume(resume)
    assert "Active Directory" in summary
    assert "Python" in summary


def test_load_master_resume_normalizes_unmigrated_string_skills(tmp_path):
    path = tmp_path / "master_resume.yaml"
    path.write_text('skills:\n  - "Active Directory"\n  - "Python"\n')
    resume = load_master_resume(path=path)
    assert resume["skills"] == [
        {"name": "Active Directory", "category": None},
        {"name": "Python", "category": None},
    ]
    assert skill_categories(resume) == []


def test_summarize_master_resume_tolerates_unmigrated_string_skills(tmp_path):
    path = tmp_path / "master_resume.yaml"
    path.write_text('skills:\n  - "Active Directory"\n')
    resume = load_master_resume(path=path)
    assert "Active Directory" in summarize_master_resume(resume)


def test_skill_categories_and_master_skills_by_category():
    resume = {
        "skills": [
            {"name": "Windows Server", "category": "Systems"},
            {"name": "Active Directory", "category": "Systems"},
            {"name": "Python", "category": "Scripting and tools"},
        ]
    }
    assert skill_categories(resume) == ["Systems", "Scripting and tools"]
    assert master_skills_by_category(resume) == {
        "Systems": ["Windows Server", "Active Directory"],
        "Scripting and tools": ["Python"],
    }
