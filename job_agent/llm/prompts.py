from __future__ import annotations

# OPM General Schedule Qualification Standards, Information Technology
# Management Series 2210, Alternative A:
# https://www.opm.gov/policy-data-oversight/classification-qualifications/
# general-schedule-qualification-standards/2200/information-technology-it-
# management-series-2210-alternative-a
_OPM_2210_RULES = (
    "Federal IT (occupational series 2210) qualification standards: every "
    "2210 grade, including GS-5, requires IT-related experience "
    "demonstrating four competencies -- Attention to Detail, Customer "
    "Service, Oral Communication, and Problem Solving -- and an "
    "internship, part-time job, relevant coursework, or a personal project "
    "can demonstrate these just as well as paid full-time work. GS-5 "
    "additionally qualifies with a bachelor's degree in a qualifying field "
    "(information systems/management information systems counts) or 24 "
    "semester hours in such fields -- there is no separate years-of-"
    "experience requirement at GS-5. GS-7 additionally qualifies with one "
    "year of graduate education, OR Superior Academic Achievement (an "
    "overall GPA of 3.0+, a GPA of 3.5+ in the major, class standing in "
    "the top third, or membership in a qualifying honor society), OR one "
    "year of specialized experience at the GS-5 level. When judging fit "
    "against GS-5 or GS-7, never penalize the candidate for lacking a "
    "specific NUMBER OF YEARS of paid professional experience if they "
    "meet the GS-5/GS-7 education alternative -- that years-of-experience "
    "figure simply does not apply at those grades."
)

SCORE_SYSTEM_PROMPT = (
    "You are a precise, conservative resume-fit evaluator. You rate how well "
    "a candidate's resume matches a job description. You never invent "
    "candidate qualifications. When extracting requirements from the job "
    "description, you are careful to distinguish language that marks a "
    "requirement as REQUIRED/MUST-HAVE from language that marks it as "
    "PREFERRED/NICE-TO-HAVE/A PLUS -- only required items go in the required "
    "fields below; preferred ones are not requirements and must be omitted "
    "from them. You respond only with the requested JSON.\n\n" + _OPM_2210_RULES
)

SCORE_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "score": {"type": "integer", "minimum": 0, "maximum": 100},
        "reason": {"type": "string"},
        "requires_clearance": {
            "type": "boolean",
            "description": (
                "True only if the candidate must ALREADY hold an active security "
                "clearance at time of hire -- e.g. 'active Secret clearance "
                "required', 'must currently hold TS/SCI', 'current clearance "
                "required at start'. False for the far more common federal/"
                "defense phrasing that only requires being ABLE to obtain one: "
                "'must be able to obtain and maintain a Secret clearance', "
                "'eligible for a security clearance', 'subject to a background "
                "investigation', 'Public Trust', or 'clearance preferred'. If "
                "the wording is ambiguous, use False -- never reject a job on "
                "a guess."
            ),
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
        "missing_required_skills": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Skills, tools, or kinds of experience the posting marks as "
                "REQUIRED (never preferred/a plus) that the candidate's resume "
                "does NOT show. Short noun phrases, e.g. 'Active Directory', "
                "'ServiceNow', 'help desk experience'. Exclude certifications "
                "and years-of-experience counts (they have their own fields). "
                "Empty array if nothing required is missing."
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
        "is_internship": {
            "type": "boolean",
            "description": "True if this posting is for an internship/co-op position.",
        },
        "requires_current_enrollment": {
            "type": "boolean",
            "description": (
                "True only if the posting states, as an actual REQUIREMENT, "
                "that the candidate must be currently enrolled in a degree "
                "program. False if enrollment is merely preferred, if the "
                "posting accepts recent graduates or 'interest in pursuing' "
                "a degree as an alternative, or if the posting isn't an "
                "internship at all."
            ),
        },
    },
    "required": [
        "score",
        "reason",
        "requires_clearance",
        "required_min_years_experience",
        "required_certifications",
        "missing_required_skills",
        "gap_note",
        "is_internship",
        "requires_current_enrollment",
    ],
    "additionalProperties": False,
}


def build_score_prompt(
    resume_summary: str,
    job_title: str,
    job_company: str,
    job_description: str,
    grade_low: str | None = None,
    grade_high: str | None = None,
    pay_plan: str | None = None,
) -> str:
    # Most federal postings are General Schedule, but not all -- e.g. the
    # judicial branch's own Court Personnel System ("CL") uses this same
    # LowGrade/HighGrade shape with its own, much higher grade numbers.
    # Mislabeling a CL-25 posting as "GS-25" would be actively wrong
    # (grade 25 doesn't exist on the GS scale), so use whatever pay plan
    # code the posting actually reported.
    plan = pay_plan or "GS"
    # The OPM 2210 rules above are specifically General Schedule standards
    # (GG is the same schedule under a different pay-plan code, used by a
    # few agencies e.g. DISA) -- they do not apply to other federal pay
    # plans (CL, NH, FP, ZP, NF, ...), which have their own, different
    # qualification requirements. Telling the model to apply GS-5/GS-7
    # exceptions to e.g. a CL (Court Personnel System) posting would
    # wrongly suppress a real years-of-experience requirement.
    grade_note = ""
    if grade_low and plan in ("GS", "GG"):
        if grade_high and grade_high != grade_low:
            grade_note = (
                f"This posting spans {plan}-{grade_low} to {plan}-{grade_high}. Judge the "
                f"candidate's fit against the LOWEST grade in that range, {plan}-{grade_low}, "
                "per the federal IT qualification standards above.\n\n"
            )
        else:
            grade_note = (
                f"This posting is {plan}-{grade_low}. Judge the candidate's fit against "
                "that grade per the federal IT qualification standards above.\n\n"
            )
    elif grade_low:
        grade_note = (
            f"This posting's pay plan is {plan}, not General Schedule/GG -- the OPM 2210 "
            "GS-5/GS-7 qualification standards above do NOT apply to it. Judge required "
            "experience and education normally, strictly from this posting's own stated "
            "requirements, without those GS-5/GS-7 exceptions.\n\n"
        )
    return (
        grade_note +
        "Rate how well this candidate's resume fits this job on a scale of "
        "0-100, where 100 is a perfect match. Judge based only on skills, "
        "experience, and education that actually appear in the resume. "
        "Give a one-sentence reason. Also extract, strictly from language in "
        "the job description that marks something as REQUIRED/MUST-HAVE "
        "(never from 'preferred'/'nice to have'/'a plus' language): whether "
        "the candidate must ALREADY hold an active security clearance at "
        "time of hire (false if the posting only requires being able to "
        "obtain one, e.g. 'must be able to obtain and maintain a clearance', "
        "'eligible for a clearance', 'subject to a background investigation', "
        "'Public Trust', or 'clearance preferred' -- use false if ambiguous, "
        "never reject on a guess), the minimum years of "
        "experience required (null if none stated as required), and any "
        "required certification names. Also determine whether this is an "
        "internship/co-op posting, and whether it REQUIRES current "
        "enrollment in a degree program (not merely preferred, and not if "
        "the posting accepts 'interest in pursuing' a degree or recent "
        "graduates as an alternative). List any REQUIRED skills, tools or "
        "kinds of experience the resume does not show (not certifications "
        "or years) as missing_required_skills. Finally, write a one-sentence "
        "gap_note naming the single biggest honest gap, if any.\n\n"
        f"CANDIDATE RESUME SUMMARY:\n{resume_summary}\n\n"
        f"JOB: {job_title} at {job_company}\n\n"
        f"JOB DESCRIPTION:\n{job_description}\n"
    )
