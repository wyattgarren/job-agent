from __future__ import annotations

from job_agent.llm.prompts import SCORE_RESPONSE_SCHEMA, build_score_prompt

# Regression guard for the requires_clearance wording -- federal/defense
# postings constantly use "able to obtain" phrasing, which is materially
# different from "must already hold an active clearance". This doesn't
# test model judgment (no live LLM call is appropriate in this suite); it
# just pins the instructive wording so it can't silently regress.

TRUE_EXAMPLES = ["active Secret clearance required", "TS/SCI", "current clearance required"]
FALSE_EXAMPLES = [
    "able to obtain and maintain",
    "eligible for a security clearance",
    "subject to a background investigation",
    "Public Trust",
]


def test_schema_description_distinguishes_active_from_obtainable_clearance():
    description = SCORE_RESPONSE_SCHEMA["properties"]["requires_clearance"]["description"]
    for phrase in TRUE_EXAMPLES + FALSE_EXAMPLES:
        assert phrase in description, phrase
    assert "ambiguous" in description.lower()


def test_prompt_text_also_distinguishes_active_from_obtainable_clearance():
    prompt = build_score_prompt("resume", "IT Specialist", "Dept of Example", "job description text")
    assert "ALREADY hold an active security clearance" in prompt
    assert "able to obtain" in prompt
    assert "ambiguous" in prompt.lower()


def test_score_schema_asks_for_missing_required_skills_for_the_gaps_report():
    prop = SCORE_RESPONSE_SCHEMA["properties"]["missing_required_skills"]
    assert prop["type"] == "array"
    assert "REQUIRED" in prop["description"]
    assert "missing_required_skills" in SCORE_RESPONSE_SCHEMA["required"]
    prompt = build_score_prompt("resume", "IT Specialist", "Dept of Example", "job description text")
    assert "missing_required_skills" in prompt
