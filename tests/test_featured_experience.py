"""Jobs marked always_include_for a track in master_resume.yaml stay on
every resume tailored for that track. No network or LLM calls."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from pypdf import PdfReader
from sqlmodel import select

import job_agent.tailor.pipeline as pipeline_module
from job_agent.config import Settings
from job_agent.models import Application, ATSType, Job, JobState, JobTrack
from job_agent.resume import featured_experience
from job_agent.tailor.render_pdf import _resume_context, _trim_once
from job_agent.tailor.tailor import (
    AI_EMPHASIS,
    SALES_EMPHASIS,
    ensure_featured_experience,
    track_emphasis,
)

CAFE = {
    "company": "Corner Cafe",
    "title": "Team Member",
    "bullets": ["Worked in customer service while in high school."],
    "always_include_for": ["sales"],
}
MASTER = {
    "contact": {"name": "Jordan Ellis"},
    "experience": [
        {"company": "Coffee Stand", "title": "Shift Lead", "bullets": ["Resolved customer complaints."]},
        {"company": "Fence Co", "title": "Crewman", "bullets": ["Installed fencing."]},
        CAFE,
    ],
}


def _content(*companies: str) -> dict:
    return {
        "summary": "",
        "skill_groups": [],
        "projects": [],
        "cover_letter": "Hello.",
        "experience": [
            {k: e[k] for k in ("company", "title", "bullets")}
            for e in MASTER["experience"]
            if e["company"] in companies
        ],
    }


def _companies(content: dict) -> list[str]:
    return [e["company"] for e in content["experience"]]


@pytest.mark.parametrize("value", [["sales"], ["it", "Sales"], "sales"])
def test_featured_experience_reads_list_or_string_in_any_case(value):
    master = {"experience": [{**CAFE, "always_include_for": value}]}
    assert [e["company"] for e in featured_experience(master, "SALES")] == ["Corner Cafe"]
    assert featured_experience(master, "AI") == []


def test_emphasis_names_the_job_only_on_its_track():
    assert "Team Member at Corner Cafe" in track_emphasis(JobTrack.SALES, MASTER)
    assert track_emphasis(JobTrack.SALES, MASTER).startswith(SALES_EMPHASIS)
    assert track_emphasis(JobTrack.IT, MASTER) == ""
    assert track_emphasis(JobTrack.AI, MASTER) == AI_EMPHASIS


def test_missing_job_is_added_after_the_lead_entry_word_for_word():
    result = ensure_featured_experience(_content("Coffee Stand", "Fence Co"), MASTER, JobTrack.SALES)
    assert _companies(result) == ["Coffee Stand", "Corner Cafe", "Fence Co"]
    assert result["experience"][1]["bullets"] == CAFE["bullets"]


def test_job_the_model_already_included_is_left_alone():
    content = _content("Coffee Stand", "Corner Cafe")
    content["experience"][1]["bullets"] = ["Worked in customer service."]
    assert ensure_featured_experience(content, MASTER, JobTrack.SALES) == content


def test_other_tracks_are_unchanged():
    content = _content("Coffee Stand")
    assert ensure_featured_experience(content, MASTER, JobTrack.IT) == content


def test_trim_drops_another_job_instead_of_the_featured_one():
    content = _content("Coffee Stand", "Fence Co", "Corner Cafe")
    ctx = _resume_context(content, MASTER, [CAFE])
    steps = []
    while (step := _trim_once(ctx)) is not None:
        steps.append(step)
    assert steps == ["job Crewman, Fence Co"]
    assert _companies(ctx) == ["Coffee Stand", "Corner Cafe"]


@pytest.mark.parametrize("track,expected", [(JobTrack.SALES, True), (JobTrack.IT, False)])
def test_pipeline_puts_the_job_on_the_sales_pdf(session, monkeypatch, tmp_path: Path, track, expected):
    report = SimpleNamespace(passed=True, flags=[], to_dict=lambda: {"passed": True, "flags": []})
    result = SimpleNamespace(content=_content("Coffee Stand"), report=report, attempts=1)
    monkeypatch.setattr(pipeline_module, "tailor_with_retry", lambda *a, **k: result)
    monkeypatch.setattr(pipeline_module, "get_llm_client", lambda settings: object())
    monkeypatch.setattr(pipeline_module, "expire_if_dead", lambda *a: False)
    job = Job(
        ats_type=ATSType.GREENHOUSE, company="Acme", title="Sales Development Representative",
        url="https://example.com/1", description_raw="Sell.", state=JobState.SCORED, track=track,
    )
    session.add(job)
    session.commit()
    settings = Settings()
    settings.paths.output_dir = str(tmp_path)

    pipeline_module.tailor_job(session, settings, job, master_resume=MASTER)

    app = session.exec(select(Application).where(Application.job_id == job.id)).one()
    text = PdfReader(app.resume_pdf_path).pages[0].extract_text()
    assert ("Corner Cafe" in text) is expected
    assert ("Corner Cafe" in _companies(json.loads(app.tailored_content_json))) is expected
