"""Fixed rules for every tailored resume (both tracks):

1. The summary keeps the master resume's own opening word for word; only
   what follows is tailored.
2. Education comes right after the summary.
3. Education honors (e.g. the ETS Major Field Test percentile) always
   print and are never cut to fit one page.

No network or LLM calls: the LLM is a stub and PDFs are rendered locally.
"""

from __future__ import annotations

import copy
from pathlib import Path

from pypdf import PdfReader

from job_agent.llm.base import LLMResponse
from job_agent.resume import education_honors, summarize_master_resume, summary_opening
from job_agent.tailor.render_pdf import LAYOUTS, _env, _resume_context, render_resume_pdf_one_page
from job_agent.tailor.tailor import build_tailor_prompt, tailor_with_retry
from job_agent.tailor.validator import validate_tailored_content

OPENING = (
    "College graduate with a BBA in Management Information Systems "
    "(Georgia College & State University, December 2026)"
)
ETS = "93rd percentile nationally on the ETS Major Field Test in Business"

_SKILL_GROUP_LABELS = ["Systems", "Networking", "Scripting and tools", "Support"]


def _skill_groups(**by_label: list[str]) -> list[dict]:
    return [{"label": label, "skills": by_label.get(label, [])} for label in _SKILL_GROUP_LABELS]


MASTER = {
    "contact": {"name": "Wyatt Garren", "email": "w@example.com", "phone": "555-0100", "location": "GA"},
    # Folded YAML (">") leaves single spaces, but line breaks are tolerated too.
    "summary": (
        "College graduate with a BBA in Management Information Systems (Georgia College & State University,\n"
        "  December 2026) seeking an entry-level IT Technician role, with hands-on help desk experience."
    ),
    "skills": [
        {"name": "Active Directory", "category": "Systems"},
        {"name": "Python", "category": "Scripting and tools"},
        {"name": "DNS", "category": "Networking"},
        {"name": "Ticketing", "category": "Support"},
    ],
    "education": [
        {
            "institution": "Georgia College & State University",
            "degree": "Bachelor of Business Administration",
            "field": "Management Information Systems",
            "grad_date": "2026-12",
            "gpa": 3.35,
            "honors": [ETS],
        }
    ],
    "experience": [
        {
            "company": "Campus IT",
            "title": "Help Desk Technician",
            "start_date": "2024-08",
            "end_date": "2026-12",
            "bullets": ["Resolved help desk tickets for students and staff."],
        }
    ],
    "certifications": [],
    "projects": [],
}

GOOD_SUMMARY = OPENING + " seeking an entry-level sales role, with hands-on help desk experience."


def _tailored(summary: str = GOOD_SUMMARY) -> dict:
    return {
        "summary": summary,
        "skill_groups": _skill_groups(**{"Scripting and tools": ["Python"]}),
        "experience": [
            {
                "company": "Campus IT",
                "title": "Help Desk Technician",
                "bullets": ["Resolved help desk tickets for students and staff."],
            }
        ],
        "cover_letter": "I am excited to apply.",
    }


# --- 1. Summary opening ------------------------------------------------------


def test_summary_opening_is_master_summary_up_to_seeking():
    assert summary_opening(MASTER) == OPENING


def test_explicit_summary_opening_wins():
    master = {**MASTER, "summary_opening": "Recent graduate"}
    assert summary_opening(master) == "Recent graduate"


def test_no_opening_when_summary_has_no_seeking():
    assert summary_opening({"summary": "IT generalist."}) == ""


def test_prompt_tells_model_to_keep_opening_word_for_word():
    prompt = build_tailor_prompt(MASTER, "SDR", "Acme", "Sell things.")
    assert f'exactly this text, copied word for word: "{OPENING}"' in prompt


def test_validator_accepts_summary_that_keeps_opening():
    report = validate_tailored_content(_tailored(), MASTER)
    assert report.passed, report.flags


def test_validator_flags_stilted_rewrite_of_opening():
    stilted = (
        "BBA in Management Information Systems (Georgia College & State University, "
        "December 2026) seeking an entry-level sales role."
    )
    report = validate_tailored_content(_tailored(stilted), MASTER)
    assert [f.category for f in report.flags] == ["summary_opening"]


def test_tailor_retries_when_opening_is_dropped():
    class StubLLM:
        def __init__(self):
            self.prompts = []
            self.answers = [_tailored("BBA in Management Information Systems seeking a role."), _tailored()]

        def complete(self, prompt, **kwargs):
            self.prompts.append(prompt)
            return LLMResponse(text="", parsed=self.answers.pop(0), raw={}, model="test", cost_info=None)

    llm = StubLLM()
    result = tailor_with_retry(llm, MASTER, "SDR", "Acme", "Sell things.")
    assert result.report.passed and result.attempts == 2
    assert "must start with exactly this text" in llm.prompts[1]


# --- 2. Education right after summary ---------------------------------------


def _html(master: dict, tailored: dict) -> str:
    ctx = _resume_context(tailored, master)
    return _env.get_template("resume.html.jinja").render(layout=LAYOUTS[0], projects_first=False, **ctx)


def test_education_comes_right_after_summary():
    html = _html(MASTER, _tailored())
    headings = [h for h in ("Summary", "Education", "Skills", "Experience") if f"<h2>{h}</h2>" in html]
    order = sorted(headings, key=lambda h: html.index(f"<h2>{h}</h2>"))
    assert order[:2] == ["Summary", "Education"]


def test_education_is_first_section_when_summary_was_trimmed():
    html = _html(MASTER, _tailored(summary=""))
    first_h2 = html.index("<h2>")
    assert html[first_h2:].startswith("<h2>Education</h2>")


# --- 3. Education honors (ETS percentile) -------------------------------------


def test_honors_render_under_education():
    html = _html(MASTER, _tailored())
    edu = html[html.index("<h2>Education</h2>"):html.index("<h2>Skills</h2>")]
    assert ETS in edu


def test_honors_accept_a_single_string():
    assert education_honors({"honors": ETS}) == [ETS]
    assert education_honors({}) == []


def test_honors_survive_heavy_one_page_trimming(tmp_path: Path):
    master = copy.deepcopy(MASTER)
    master["experience"] = [
        {"company": f"Co {i}", "title": f"Role {i}", "start_date": "2024-01", "end_date": "Present"}
        for i in range(6)
    ]
    long = "Resolved account access, printer and network issues for staff and students across campus."
    tailored = _tailored()
    tailored["experience"] = [
        {"company": f"Co {i}", "title": f"Role {i}", "bullets": [long] * 8} for i in range(6)
    ]
    result = render_resume_pdf_one_page(tailored, master, tmp_path / "resume.pdf")
    assert result.trimmed, "fixture should be long enough to force trimming"
    assert result.fits_one_page
    text = " ".join(PdfReader(str(result.path)).pages[0].extract_text().split())
    assert "93rd percentile nationally on the ETS Major Field Test in Business" in text


def test_validator_accepts_honors_mentioned_in_summary_and_cover_letter():
    tailored = _tailored(GOOD_SUMMARY + " Scored in the 93rd percentile on the ETS Major Field Test in Business.")
    tailored["cover_letter"] = f"I scored in the {ETS}."
    report = validate_tailored_content(tailored, MASTER)
    assert report.passed, report.flags


def test_validator_still_flags_invented_percentile():
    tailored = _tailored(GOOD_SUMMARY + " Scored in the 99th percentile on the ETS Major Field Test.")
    report = validate_tailored_content(tailored, MASTER)
    assert any(f.token == "99" for f in report.flags)


def test_scoring_summary_includes_honors():
    assert ETS in summarize_master_resume(MASTER)


def test_trimmer_cuts_summary_back_to_opening_never_below():
    from job_agent.tailor.render_pdf import _trim_once

    ctx = _resume_context(_tailored(), MASTER)
    ctx["experience"][0]["bullets"] = ["one"]
    steps = []
    while (step := _trim_once(ctx)) is not None:
        steps.append(step)
    assert steps == ["the summary after its opening"]
    assert ctx["summary"] == OPENING


def test_trimmer_still_removes_summary_when_there_is_no_fixed_opening():
    from job_agent.tailor.render_pdf import _trim_once

    master = {**MASTER, "summary": "IT generalist."}
    ctx = _resume_context(_tailored("IT generalist with help desk experience."), master)
    ctx["experience"][0]["bullets"] = ["one"]
    assert _trim_once(ctx) == "the summary"
    assert ctx["summary"] == ""
