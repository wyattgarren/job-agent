from __future__ import annotations

SCORE_SYSTEM_PROMPT = (
    "You are a precise, conservative resume-fit evaluator. You rate how well "
    "a candidate's resume matches a job description. You never invent "
    "candidate qualifications. When extracting requirements from the job "
    "description, you are careful to distinguish language that marks a "
    "requirement as REQUIRED/MUST-HAVE from language that marks it as "
    "PREFERRED/NICE-TO-HAVE/A PLUS -- only required items go in the required "
    "fields below; preferred ones are not requirements and must be omitted "
    "from them. You respond only with the requested JSON."
)

SCORE_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "score": {"type": "integer", "minimum": 0, "maximum": 100},
        "reason": {"type": "string"},
        "requires_clearance": {
            "type": "boolean",
            "description": "True only if the posting requires an active security clearance.",
        },
        "required_min_years_experience": {
            "type": ["integer", "null"],
            "description": (
                "The minimum years of experience the posting states as REQUIRED "
                "(not preferred), or null if none is required. For a stated "
                "range or '5+' style phrasing, use the lower bound."
            ),
        },
        "required_certifications": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Certification names the posting marks as REQUIRED, never ones "
                "merely preferred/a plus. Empty array if none."
            ),
        },
        "gap_note": {
            "type": "string",
            "description": (
                "One short, honest, conservative sentence naming the single "
                "biggest real gap between the candidate's actual resume and "
                "this job's requirements (e.g. 'wants 2 yrs of IT experience, "
                "you have 0 professional IT experience'). Empty string if "
                "there's no real gap worth naming."
            ),
        },
    },
    "required": [
        "score",
        "reason",
        "requires_clearance",
        "required_min_years_experience",
        "required_certifications",
        "gap_note",
    ],
    "additionalProperties": False,
}


def build_score_prompt(resume_summary: str, job_title: str, job_company: str, job_description: str) -> str:
    return (
        "Rate how well this candidate's resume fits this job on a scale of "
        "0-100, where 100 is a perfect match. Judge based only on skills, "
        "experience, and education that actually appear in the resume. "
        "Give a one-sentence reason. Also extract, strictly from language in "
        "the job description that marks something as REQUIRED/MUST-HAVE "
        "(never from 'preferred'/'nice to have'/'a plus' language): whether "
        "an active security clearance is required, the minimum years of "
        "experience required (null if none stated as required), and any "
        "required certification names. Finally, write a one-sentence "
        "gap_note naming the single biggest honest gap, if any.\n\n"
        f"CANDIDATE RESUME SUMMARY:\n{resume_summary}\n\n"
        f"JOB: {job_title} at {job_company}\n\n"
        f"JOB DESCRIPTION:\n{job_description}\n"
    )
