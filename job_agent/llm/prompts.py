from __future__ import annotations

import re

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


# --- Sales track -----------------------------------------------------------
# Same single scoring call per job as the IT track, with its own rubric.
# The schema is the IT one plus two fields, so score_rules' hard blockers
# and the skill-gaps report read it the same way.

SALES_SCORE_SYSTEM_PROMPT = (
    "You are a precise, conservative resume-fit evaluator for entry-level "
    "SALES roles. The candidate is a new MIS graduate with an IT support "
    "background who wants to move into sales, ideally selling technology "
    "(software, SaaS, cloud, managed IT services, IT hardware). You never "
    "invent candidate qualifications, and you never treat IT support work "
    "as if it were sales experience. When extracting requirements, only "
    "language that marks something as REQUIRED/MUST-HAVE counts; "
    "preferred/nice-to-have items are omitted from the required fields. "
    "You respond only with the requested JSON."
)

SALES_SCORE_RESPONSE_SCHEMA = {
    **SCORE_RESPONSE_SCHEMA,
    "properties": {
        **SCORE_RESPONSE_SCHEMA["properties"],
        "pay_structure": {
            "type": "string",
            "enum": ["base_plus_commission", "commission_only", "salary", "unknown"],
            "description": (
                "How the role pays, from the posting's own words. "
                "base_plus_commission: a base salary or hourly wage plus "
                "commission/bonus/OTE. commission_only: no base pay at all "
                "(e.g. '100% commission', 'commission only', 1099 with no "
                "base). salary: fixed pay with no commission mentioned. "
                "unknown: the posting doesn't say."
            ),
        },
        "is_tech_sales": {
            "type": "boolean",
            "description": (
                "True if the role sells technology: software/SaaS, cloud, "
                "cybersecurity, managed IT services, telecom/networking, or "
                "computer hardware. False for other products (insurance, "
                "real estate, solar, cars, medical devices, staffing, ...)."
            ),
        },
    },
    "required": [*SCORE_RESPONSE_SCHEMA["required"], "pay_structure", "is_tech_sales"],
}


def build_sales_score_prompt(
    resume_summary: str, job_title: str, job_company: str, job_description: str
) -> str:
    return (
        "Rate how well this candidate fits this entry-level SALES job on a "
        "scale of 0-100, judging only what actually appears in the resume. "
        "Use this rubric:\n"
        "- Strong positives: customer-facing work (help desk, support, "
        "service), clear written and verbal communication, measurable "
        "results, a business degree, and technical knowledge the role's "
        "product needs.\n"
        "- Tech sales (software, SaaS, cloud, cybersecurity, managed IT, "
        "networking, IT hardware) is the candidate's goal: score these on "
        "fit alone. For sales of anything else, subtract about 15 points, "
        "so only a strong, high-upside non-tech role still passes.\n"
        "- Entry-level titles (SDR, BDR, inside sales, sales development, "
        "associate/junior account executive) fit a new graduate. A role "
        "that REQUIRES prior closing experience or an existing book of "
        "business is a poor fit.\n"
        "- Real base-plus-commission or OTE pay is good. Commission-only "
        "pay is allowed but riskier: subtract about 10 points unless the "
        "posting names a real company and clear product.\n"
        "Give a one-sentence reason. Also extract, strictly from REQUIRED "
        "language (never preferred/nice-to-have): whether an active "
        "security clearance must already be held at hire (false if only "
        "'able to obtain' or ambiguous), the minimum years of experience "
        "required (null if none), any required certifications or licenses "
        "(e.g. a state insurance license), whether it's an internship and "
        "whether it REQUIRES current enrollment, and any REQUIRED skills or "
        "kinds of experience the resume does not show (e.g. 'B2B sales "
        "experience', 'Salesforce', 'cold calling') as "
        "missing_required_skills. Classify pay_structure and is_tech_sales. "
        "Finally, write a one-sentence gap_note naming the single biggest "
        "honest gap, if any.\n\n"
        f"CANDIDATE RESUME SUMMARY:\n{resume_summary}\n\n"
        f"JOB: {job_title} at {job_company}\n\n"
        f"JOB DESCRIPTION:\n{job_description}\n"
    )


# --- AI track --------------------------------------------------------------
# Entry-level AI, automation and AI-assisted engineering roles. Same single
# call, prompt and schema as the IT track, with this rubric in front.

AI_SCORE_SYSTEM_PROMPT = (
    "You are a precise, conservative resume-fit evaluator for entry-level "
    "AI, automation and AI-assisted software roles. The candidate is a new "
    "MIS graduate. You never invent candidate qualifications, and you never "
    "treat personal or class projects as if they were paid work. When "
    "extracting requirements, only language that marks something as "
    "REQUIRED/MUST-HAVE counts; preferred/nice-to-have items are omitted "
    "from the required fields. You respond only with the requested JSON."
)

_AI_RUBRIC = (
    "This is an AI/AUTOMATION role. Use this rubric:\n"
    "- Strong positives, when the resume shows them: hands-on use of AI "
    "tools, checking AI output for errors, automating real tasks, "
    "programming or scripting, working with APIs, databases, Git or cloud "
    "services. Projects and coursework count wherever the posting accepts "
    "them or asks for no paid experience.\n"
    "- Programs that hire and train new graduates, and analyst, associate "
    "or junior titles, fit well.\n"
    "- When the posting asks for a computer science degree 'or a related "
    "field', an information systems degree meets it. An already completed "
    "degree meets a 'graduating by' date that is later.\n"
    "- Poor fit: roles that REQUIRE paid software engineering, data science "
    "or machine learning experience, training or researching models, or a "
    "graduate degree.\n\n"
)


def build_ai_score_prompt(
    resume_summary: str, job_title: str, job_company: str, job_description: str
) -> str:
    return _AI_RUBRIC + build_score_prompt(resume_summary, job_title, job_company, job_description)


# --- Controls and networks trial -------------------------------------------
# Building controls, SCADA and OT security. Same single call, prompt and
# schema as the IT track, with this rubric in front. The IT rubric scored
# every one of these jobs as a miss, even a posting that takes computer
# science "OR equivalent" in place of trade experience.

OT_SCORE_SYSTEM_PROMPT = (
    "You are a precise, conservative resume-fit evaluator for entry-level "
    "building controls, SCADA and operational technology (OT) roles. The "
    "candidate is a new MIS graduate with an IT background and is new to "
    "controls. You never invent candidate qualifications, and you never "
    "treat IT work, labs or class projects as if they were electrical, "
    "HVAC, PLC or building automation experience. When extracting "
    "requirements, only language that marks something as REQUIRED/MUST-HAVE "
    "counts; preferred/nice-to-have items are omitted from the required "
    "fields. You respond only with the requested JSON."
)

_OT_RUBRIC = (
    "This is a CONTROLS/OPERATIONAL TECHNOLOGY role. Before scoring, read "
    "the posting's required education and experience and decide whether a "
    "computing background is a way in. Then use this rubric:\n"
    "- Computing IS a way in when the required qualifications name computer "
    "science, information systems, IT or networking as one accepted "
    "background, or when the posting says it takes people with no trade "
    "experience. General company lines about training and growth don't "
    "count. In a list joined by 'or', meeting one item is enough. An "
    "information systems degree meets 'computer science or equivalent', and "
    "together with hands-on IT projects it can stand in for up to about one "
    "year of experience in that field.\n"
    "- Computing is NOT a way in when the only accepted backgrounds are "
    "trades (electrical, HVAC, mechanical, electronics, PLC, building "
    "automation). 'Or equivalent' and 'related field' then mean a similar "
    "trade, and a general 'technical degree' does not make computing one "
    "of them. A computing background that is only preferred is not a way "
    "in either.\n"
    "- Score 40-64, a reach, when computing is a way in and the required "
    "minimum is about one year or less, even if the candidate still lacks "
    "trade knowledge such as wiring diagrams or basic electronics. Go "
    "lower in that range for more missing trade knowledge.\n"
    "- Score 65 or more only when the daily work is mainly networks, "
    "Windows systems, databases, security or documentation that the resume "
    "actually shows.\n"
    "- Score below 25 when the posting REQUIRES hands-on electrical, HVAC, "
    "PLC, SCADA or controls experience, or a trade license, and computing "
    "is not a way in.\n"
    "- Score 25-39 when computing is a way in but the posting requires two "
    "or more years of experience or mostly independent trade work.\n"
    "- In the reason, say whether the posting accepts a computing "
    "background. Still list every required trade skill the resume lacks in "
    "missing_required_skills, and name the biggest one in gap_note.\n\n"
)


# Hands-on network jobs joined the trial on 2026-12-28. They need their own
# rubric: the controls one asks whether computing is an accepted background,
# but fiber and cabling postings often ask for no background at all.
FIELD_SCORE_SYSTEM_PROMPT = (
    "You are a precise, conservative resume-fit evaluator for entry-level "
    "hands-on network roles: fiber, structured cabling, low voltage and "
    "data center technicians. The candidate is a new MIS graduate with an "
    "IT background and is new to this field work. You never invent "
    "candidate qualifications, and you never treat IT work, labs or class "
    "projects as if they were fiber splicing, cable installation, "
    "electrical or data center experience. When extracting requirements, "
    "only language that marks something as REQUIRED/MUST-HAVE counts; "
    "preferred/nice-to-have items are omitted from the required fields. "
    "You respond only with the requested JSON."
)

_FIELD_RUBRIC = (
    "This is a HANDS-ON NETWORK role. Before scoring, read the posting's "
    "required education and experience and decide whether it is open to "
    "someone new to field work. Then use this rubric:\n"
    "- It IS open when it requires no field experience, says it trains or "
    "only asks for willingness to learn, or accepts IT, networking or "
    "technical education in place of field experience. General company "
    "lines about growth don't count. In a list joined by 'or', meeting one "
    "item is enough. A four-year information systems degree counts as "
    "technical training where the posting accepts training.\n"
    "- It is NOT open when it requires paid fiber, cabling, low-voltage, "
    "electrical, HVAC or data center experience, or a trade license, with "
    "no other way in.\n"
    "- Score 40-64, a reach, when it is open and the required minimum is "
    "about one year or less, even if the candidate lacks the hands-on "
    "skills it teaches. Go higher in that range when the work also uses "
    "networking, tickets, Windows or documentation that the resume shows, "
    "and lower for more missing skills.\n"
    "- Score 65 or more only when it is open and the daily work is mainly "
    "things the resume actually shows.\n"
    "- Score 25-39 when it is open but still requires two or more years of "
    "work experience, or most of the job is travel away from home.\n"
    "- Score below 25 when it is not open.\n"
    "- In the reason, say whether the posting is open to someone new to "
    "field work, and mention heavy travel. Still list every required skill "
    "the resume lacks in missing_required_skills, and name the biggest one "
    "in gap_note.\n\n"
)

_FIELD_TITLE_RE = re.compile(
    r"\b(?:fiber|splic\w+|broadband|cabl(?:e|ing)|low[- ]voltage|telecom\w*|data center"
    r"|critical operations|security project specialist)\b",
    re.IGNORECASE,
)


def is_field_network_title(title: str) -> bool:
    """Which of the trial's two rubrics a job gets: hands-on network, or
    controls when False."""
    return bool(_FIELD_TITLE_RE.search(title))


def build_field_score_prompt(
    resume_summary: str, job_title: str, job_company: str, job_description: str
) -> str:
    return _FIELD_RUBRIC + build_score_prompt(resume_summary, job_title, job_company, job_description)


def build_ot_score_prompt(
    resume_summary: str, job_title: str, job_company: str, job_description: str
) -> str:
    return _OT_RUBRIC + build_score_prompt(resume_summary, job_title, job_company, job_description)
