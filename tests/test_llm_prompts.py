from __future__ import annotations

from job_agent.llm.prompts import SCORE_RESPONSE_SCHEMA, SCORE_SYSTEM_PROMPT, build_score_prompt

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


def test_system_prompt_states_opm_2210_gs5_and_gs7_rules():
    text = SCORE_SYSTEM_PROMPT
    assert "GS-5" in text and "GS-7" in text
    # GS-5: bachelor's/24 semester hours, no years-of-experience requirement.
    assert "bachelor's degree" in text
    assert "24" in text
    # GS-7: grad study or Superior Academic Achievement, or GS-5 experience.
    assert "graduate education" in text
    assert "3.0" in text and "3.5" in text
    assert "honor society" in text
    # The four 2210 competencies that count regardless of grade.
    for competency in ("Attention to Detail", "Customer Service", "Oral Communication", "Problem Solving"):
        assert competency in text
    assert "internship" in text.lower()
    assert "NUMBER OF YEARS" in text


def test_build_score_prompt_tells_model_to_judge_multigrade_posting_at_lowest_grade():
    prompt = build_score_prompt(
        "resume", "IT Specialist", "Dept of Example", "job description text", grade_low="05", grade_high="09"
    )
    assert "GS-05" in prompt
    assert "GS-09" in prompt
    assert "LOWEST grade" in prompt


def test_build_score_prompt_omits_grade_note_when_no_grade_given():
    prompt = build_score_prompt("resume", "IT Specialist", "Dept of Example", "job description text")
    assert "GS-" not in prompt
    assert "LOWEST grade" not in prompt


def test_build_score_prompt_applies_opm_rules_for_gs_and_gg_pay_plans():
    for plan in ("GS", "GG"):
        prompt = build_score_prompt(
            "resume", "IT Specialist", "Dept of Example", "job description text",
            grade_low="07", grade_high="07", pay_plan=plan,
        )
        assert f"{plan}-07" in prompt
        assert "per the federal IT qualification standards above" in prompt
        assert "do NOT apply" not in prompt


def test_build_score_prompt_defaults_pay_plan_to_gs():
    prompt = build_score_prompt(
        "resume", "IT Specialist", "Dept of Example", "job description text", grade_low="07", grade_high="07"
    )
    assert "GS-07" in prompt


def test_build_score_prompt_does_not_apply_opm_gs_rules_to_non_gs_pay_plans():
    # A U.S. Courts posting's pay plan is "CL" (Court Personnel System),
    # not General Schedule -- its grade 25 doesn't exist on the GS scale,
    # and its own stated years-of-experience requirement is real and must
    # not be waived by the GS-5/GS-7 education exceptions.
    prompt = build_score_prompt(
        "resume", "IT Technician", "U.S. Courts", "job description text", grade_low="25", grade_high="25",
        pay_plan="CL",
    )
    assert "GS-25" not in prompt
    assert "CL" in prompt
    assert "do NOT apply" in prompt
    assert "per the federal IT qualification standards above" not in prompt
