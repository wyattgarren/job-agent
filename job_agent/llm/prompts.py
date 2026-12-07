from __future__ import annotations

SCORE_SYSTEM_PROMPT = (
    "You are a precise, conservative resume-fit evaluator. You rate how well "
    "a candidate's resume matches a job description. You never invent "
    "candidate qualifications. You respond only with the requested JSON."
)

SCORE_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "score": {"type": "integer", "minimum": 0, "maximum": 100},
        "reason": {"type": "string"},
    },
    "required": ["score", "reason"],
    "additionalProperties": False,
}


def build_score_prompt(resume_summary: str, job_title: str, job_company: str, job_description: str) -> str:
    return (
        "Rate how well this candidate's resume fits this job on a scale of "
        "0-100, where 100 is a perfect match. Judge based only on skills, "
        "experience, and education that actually appear in the resume. "
        "Give a one-sentence reason.\n\n"
        f"CANDIDATE RESUME SUMMARY:\n{resume_summary}\n\n"
        f"JOB: {job_title} at {job_company}\n\n"
        f"JOB DESCRIPTION:\n{job_description}\n"
    )
