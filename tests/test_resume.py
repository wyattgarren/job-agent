from __future__ import annotations

from job_agent.config import PROJECT_ROOT
from job_agent.llm.prompts import build_score_prompt
from job_agent.resume import load_master_resume, summarize_master_resume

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
