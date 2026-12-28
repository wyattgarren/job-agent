from __future__ import annotations

import pytest

from job_agent.tailor.validator import (
    check_project_bullets_verbatim,
    check_project_identity,
    check_skill_groups,
    validate_free_text,
    validate_tailored_content,
)

# Every tailored-content fixture in this file uses these 4 group labels,
# matching the categories assigned to MASTER's (and _SALES_MASTER's)
# skills below -- see _skill_groups().
_SKILL_GROUP_LABELS = ["Systems", "Networking", "Scripting and tools", "Support"]


def _skill_groups(**by_label: list[str]) -> list[dict]:
    """4 validly-labeled skill groups; skills populated from keyword args
    (use the label as written, e.g. Systems=[...]), omitted labels get an
    empty list. Covers check_skill_groups' structural requirements (4-5
    groups, real labels) without asserting anything about which specific
    skills a test cares about."""
    return [{"label": label, "skills": by_label.get(label, [])} for label in _SKILL_GROUP_LABELS]


MASTER = {
    "contact": {"name": "Wyatt Garren", "email": "w@example.com", "phone": "555", "location": "GA"},
    "summary": "MIS graduate with hands-on IT support experience.",
    "skills": [
        {"name": "Windows Server", "category": "Systems"},
        {"name": "Active Directory", "category": "Systems"},
        {"name": "Networking (TCP/IP, DNS, DHCP)", "category": "Networking"},
        {"name": "Python", "category": "Scripting and tools"},
        {"name": "SQL", "category": "Support"},
    ],
    "education": [
        {"institution": "Georgia College", "degree": "BBA", "field": "MIS", "grad_date": "2026-12", "gpa": 3.35}
    ],
    "experience": [
        {
            "company": "Acme Corp",
            "title": "IT Support Intern",
            "location": "Milledgeville, GA",
            "start_date": "2025-05",
            "end_date": "2025-08",
            "bullets": [
                "Managed network of 200+ devices using Active Directory.",
                "Resolved 50+ help desk tickets per week.",
            ],
        }
    ],
    "certifications": [{"name": "CompTIA A+", "status": "earned"}],
    "projects": [],
}


def test_faithful_rewording_passes():
    tailored = {
        "summary": "MIS graduate with a hands-on IT support background.",
        "skill_groups": _skill_groups(Systems=["Active Directory", "Windows Server"]),
        "experience": [
            {
                "company": "Acme Corp",
                "title": "IT Support Intern",
                "bullets": [
                    "Administered a 200+ device network leveraging Active Directory tools.",
                    "Closed 50+ help desk tickets weekly.",
                ],
            }
        ],
        "cover_letter": "At Acme Corp I managed Active Directory for 200+ devices.",
    }
    report = validate_tailored_content(tailored, MASTER)
    assert report.passed
    assert report.flags == []


def test_fabricated_skill_is_flagged():
    tailored = {
        "summary": "MIS graduate skilled in Kubernetes.",
        "skill_groups": _skill_groups(Systems=["Windows Server"], Networking=["Kubernetes"]),
        "experience": [{"company": "Acme Corp", "title": "IT Support Intern", "bullets": []}],
        "cover_letter": "",
    }
    report = validate_tailored_content(tailored, MASTER)
    assert not report.passed
    assert any(f.category == "skill" and f.token == "Kubernetes" for f in report.flags)
    assert any(f.category == "capitalized_term" and f.token == "Kubernetes" for f in report.flags)


def test_fabricated_number_is_flagged():
    tailored = {
        "summary": "MIS graduate.",
        "skill_groups": _skill_groups(),
        "experience": [
            {
                "company": "Acme Corp",
                "title": "IT Support Intern",
                "bullets": ["Reduced ticket backlog by 40% through better triage."],
            }
        ],
        "cover_letter": "",
    }
    report = validate_tailored_content(tailored, MASTER)
    assert not report.passed
    assert any(f.category == "number" and f.token == "40%" for f in report.flags)


def test_fabricated_employer_is_flagged():
    tailored = {
        "summary": "MIS graduate.",
        "skill_groups": _skill_groups(),
        "experience": [{"company": "Globex Inc", "title": "Sysadmin", "bullets": []}],
        "cover_letter": "",
    }
    report = validate_tailored_content(tailored, MASTER)
    assert not report.passed
    assert any(f.category == "experience_identity" for f in report.flags)


def test_existing_master_numbers_do_not_false_positive():
    tailored = {
        "summary": "Resolved 50+ help desk tickets per week at Acme Corp.",
        "skill_groups": _skill_groups(**{"Scripting and tools": ["Python"], "Support": ["SQL"]}),
        "experience": [
            {
                "company": "Acme Corp",
                "title": "IT Support Intern",
                "bullets": ["Managed network of 200+ devices using Active Directory."],
            }
        ],
        "cover_letter": "",
    }
    report = validate_tailored_content(tailored, MASTER)
    assert report.passed


def test_validate_free_text_flags_fabrication_for_screening_answers():
    good = validate_free_text(
        "I'm excited to use my Active Directory experience from Acme Corp here.",
        MASTER,
        field_name="screening_q1",
    )
    assert good.passed

    bad = validate_free_text(
        "I have 5 years of experience with Kubernetes and Docker.", MASTER, field_name="screening_q1"
    )
    assert not bad.passed
    assert any(f.token in ("Kubernetes", "Docker") for f in bad.flags)


def test_validate_free_text_empty_string_passes():
    assert validate_free_text("", MASTER).passed


def test_real_gpa_does_not_false_positive_as_fabricated_number():
    report = validate_free_text("I earned a 3.35 GPA while working part-time.", MASTER)
    assert report.passed, report.flags


def test_cover_letter_boilerplate_does_not_false_positive():
    tailored = {
        "summary": "MIS graduate.",
        "skill_groups": _skill_groups(),
        "experience": [],
        "cover_letter": (
            "Dear Hiring Team, I'm excited to apply. "
            "I graduated in December 2026. Sincerely, Wyatt Garren"
        ),
    }
    report = validate_tailored_content(tailored, MASTER, extra_allowed_terms=["IT Support Specialist", "GitLab"])
    assert report.passed, report.flags


def test_target_job_title_and_company_are_allowed_in_cover_letter():
    tailored = {
        "summary": "MIS graduate.",
        "skill_groups": _skill_groups(),
        "experience": [],
        "cover_letter": "I'd love to join GitLab as an IT Support Specialist.",
    }
    report = validate_tailored_content(tailored, MASTER, extra_allowed_terms=["IT Support Specialist", "GitLab"])
    assert report.passed, report.flags


def test_thousands_separator_number_matches_master_without_trailing_comma_bug():
    master = dict(MASTER)
    master["experience"] = [
        {
            "company": "Acme Corp",
            "title": "IT Support Intern",
            "bullets": ["Supported 1,200 users across the organization."],
        }
    ]
    tailored_bad_sentence = {
        "summary": "MIS graduate.",
        "skill_groups": _skill_groups(),
        "experience": [],
        "cover_letter": "In 2026, I will graduate.",
    }
    report = validate_free_text(tailored_bad_sentence["cover_letter"], master)
    assert report.passed, report.flags


def test_real_employer_abbreviation_with_period_does_not_false_positive():
    # Regression: "Martin Robbins Fence Co." is a real employer name. The
    # master corpus captures "Co." with its trailing period, but
    # check_capitalized_terms strips trailing punctuation off tokens from
    # the tailored text before comparing -- without the fix, the stripped
    # "Co" never matched the corpus's "Co." and got flagged as fabricated.
    master = dict(MASTER)
    master["experience"] = [
        {
            "company": "Martin Robbins Fence Co. Inc.",
            "title": "Laborer",
            "bullets": ["Installed fencing and guardrail systems."],
        }
    ]
    tailored = {
        "summary": "MIS graduate.",
        "skill_groups": _skill_groups(),
        "experience": [],
        "cover_letter": "My seasonal work for Martin Robbins Fence Co. involved hands-on installation.",
    }
    report = validate_tailored_content(tailored, master)
    assert report.passed, report.flags


def test_validate_free_text_rejects_json_object_shaped_answer():
    # Regression: a real screening-answer draft was saved as the literal
    # string '{"screening_answer": "..."}' instead of plain text and
    # passed validation since it didn't fabricate any fact -- it was
    # just malformed. check_not_json_object is the backstop.
    report = validate_free_text(
        '{"screening_answer": "I worked with Active Directory at Acme Corp."}', MASTER
    )
    assert not report.passed
    assert any(f.category == "malformed_json" for f in report.flags)


def test_validate_free_text_allows_prose_that_happens_to_start_and_end_with_braces():
    # Text that starts with "{" and ends with "}" but isn't actually
    # valid JSON (just happens to use the characters) must not be
    # mistaken for the malformed-JSON case.
    report = validate_free_text("{This is just a sentence in braces}", MASTER)
    assert report.passed


def test_slash_joined_compound_of_two_real_skills_does_not_false_positive():
    # Regression: the master resume lists "Python" and "JavaScript" as
    # separate skills (space-joined in the corpus text), but a tailored
    # summary restating them together as "Python/JavaScript" is one
    # token to the capitalized-term regex (it allows "/" as a
    # continuation char) -- neither individually nor as a compound did
    # the old code recognize it, even though both halves are real.
    master = dict(MASTER)
    master["skills"] = MASTER["skills"] + [{"name": "JavaScript", "category": "Scripting and tools"}]
    tailored = {
        "summary": "Built a game in Python/JavaScript with a teammate.",
        "skill_groups": _skill_groups(),
        "experience": [],
        "cover_letter": "",
    }
    report = validate_tailored_content(tailored, master)
    assert report.passed, report.flags


def test_slash_joined_compound_with_one_fabricated_half_still_flagged():
    # The fix must not let an entirely fabricated skill ride through
    # just because it's slash-joined with a real one.
    tailored = {
        "summary": "Built a game in Python/Rust with a teammate.",
        "skill_groups": _skill_groups(),
        "experience": [],
        "cover_letter": "",
    }
    report = validate_tailored_content(tailored, MASTER)
    assert not report.passed
    assert any(f.token == "Python/Rust" for f in report.flags)


def test_fabricated_company_ending_in_abbreviation_still_flagged():
    # The org-name scoping for "Co."/"Inc." must not let a totally
    # different, invented employer through just because it ends in the
    # same generic abbreviation as a real one elsewhere in the resume.
    master = dict(MASTER)
    master["experience"] = [
        {
            "company": "Martin Robbins Fence Co. Inc.",
            "title": "Laborer",
            "bullets": ["Installed fencing and guardrail systems."],
        }
    ]
    tailored = {
        "summary": "MIS graduate.",
        "skill_groups": _skill_groups(),
        "experience": [],
        "cover_letter": "I previously worked at Quantum Dynamics Co. as a technician.",
    }
    report = validate_tailored_content(tailored, master)
    assert not report.passed
    flagged_tokens = {f.token for f in report.flags}
    assert "Quantum" in flagged_tokens or "Dynamics" in flagged_tokens


# --- False positives seen in real runs (2026-12) -------------------------

_CERT_MASTER = {
    **MASTER,
    "certifications": [
        {"name": "CompTIA Competency Certificate: Networking", "status": "earned"},
    ],
    "projects": [
        {
            "name": "Job Agent",
            "bullets": ["Validator that checks every AI-tailored resume against real data."],
        }
    ],
}


def test_plural_of_a_real_word_passes():
    report = validate_free_text("I hold two CompTIA Competency Certificates.", _CERT_MASTER)
    assert report.passed, report.flags


def test_hyphen_compound_of_a_real_capitalized_part_passes():
    # "AI" only appears in the master as part of "AI-tailored".
    report = validate_free_text("It flags inaccurate AI-generated content.", _CERT_MASTER)
    assert report.passed, report.flags


def test_hyphen_compound_with_an_invented_capitalized_part_still_flags():
    report = validate_free_text("I ran the Kubernetes-based cluster.", _CERT_MASTER)
    assert not report.passed
    assert report.flags[0].token == "Kubernetes-based"


def test_digits_inside_the_exact_job_title_pass():
    title = "Customer Services Rep 1 GW Help Desk (CAS)"
    report = validate_free_text(
        f"I am applying for the {title} position.", MASTER, extra_allowed_terms=[title, "State of Georgia"]
    )
    assert report.passed, report.flags


def test_same_number_outside_the_job_title_still_flags():
    title = "Customer Services Rep 1"
    report = validate_free_text(
        f"For the {title} role, I bring 1 year of help desk work.", MASTER, extra_allowed_terms=[title]
    )
    assert [f.token for f in report.flags] == ["1"]


def test_company_initialism_passes():
    company = "National Oceanic and Atmospheric Administration"
    report = validate_free_text("I would bring this to NOAA.", MASTER, extra_allowed_terms=[company])
    assert report.passed, report.flags


def test_job_description_division_names_still_flag():
    company = "National Oceanic and Atmospheric Administration"
    report = validate_free_text(
        "I want to support the Marine Fisheries team.", MASTER, extra_allowed_terms=[company]
    )
    assert {f.token for f in report.flags} == {"Marine", "Fisheries"}


def test_bullet_leading_verbs_are_sentence_initial():
    tailored = {
        "summary": "",
        "skill_groups": _skill_groups(),
        "experience": [
            {
                "company": "Acme Corp",
                "title": "IT Support Intern",
                "bullets": ["Handled 50+ help desk tickets per week", "Oversaw a 200+ device network"],
            }
        ],
        "cover_letter": "",
    }
    report = validate_tailored_content(tailored, MASTER)
    assert report.passed, report.flags


def test_invented_skill_still_flags_with_plural_rule():
    # Plural matching must not turn a new skill into a known one.
    report = validate_free_text("Experienced with Kubernetes and Terraform.", MASTER)
    assert {f.token for f in report.flags} == {"Kubernetes", "Terraform"}


# --- Certification claims (hard rule: never fabricate) -------------------

_CLAIM_MASTER = {
    **MASTER,
    "summary": "Completed AWS Cloud Practitioner coursework.",
    "certifications": [
        {"name": "CompTIA A+", "status": "in_progress"},
        {"name": "CompTIA Network+", "status": "earned"},
    ],
}


def test_aws_certified_hyphenated_flags():
    report = validate_free_text("I am AWS-certified.", _CLAIM_MASTER)
    assert [f.category for f in report.flags] == ["certification_claim"]


def test_aws_certified_spaced_flags():
    report = validate_free_text("I am AWS certified.", _CLAIM_MASTER)
    assert [f.category for f in report.flags] == ["certification_claim"]


def test_comptia_certified_with_only_in_progress_a_plus_flags():
    master = {**_CLAIM_MASTER, "certifications": [{"name": "CompTIA A+", "status": "in_progress"}]}
    report = validate_free_text("A CompTIA-certified technician.", master)
    assert [f.category for f in report.flags] == ["certification_claim"]


def test_in_progress_cert_claimed_as_held_flags():
    report = validate_free_text("I am CompTIA A+ certified.", _CLAIM_MASTER)
    assert [f.category for f in report.flags] == ["certification_claim"]


def test_earned_cert_followed_by_certified_passes():
    for text in ("I am CompTIA Network+ certified.", "I am Network+ certified.", "I hold the CompTIA Network+ certification."):
        report = validate_free_text(text, _CLAIM_MASTER)
        assert report.passed, (text, report.flags)


def test_honest_in_progress_and_generic_certification_wording_passes():
    for text in ("I am pursuing CompTIA A+ certification.", "My certification coursework helped."):
        report = validate_free_text(text, _CLAIM_MASTER)
        assert report.passed, (text, report.flags)


def test_certification_claim_checked_in_tailored_bullets():
    tailored = {
        "summary": "",
        "skill_groups": _skill_groups(),
        "experience": [
            {"company": "Acme Corp", "title": "IT Support Intern", "bullets": ["Supported users as an AWS-certified tech"]}
        ],
        "cover_letter": "",
    }
    report = validate_tailored_content(tailored, _CLAIM_MASTER)
    assert "certification_claim" in [f.category for f in report.flags]


def test_job_title_phrase_only_allowed_in_cover_letter():
    title = "Customer Services Rep 1"
    tailored = {
        "summary": f"Seeking a {title} role.",
        "skill_groups": _skill_groups(),
        "experience": [{"company": "Acme Corp", "title": "IT Support Intern", "bullets": []}],
        "cover_letter": f"I am applying for the {title} position.",
    }
    report = validate_tailored_content(tailored, MASTER, extra_allowed_terms=[title])
    assert [(f.field, f.token) for f in report.flags] == [("summary", "1")]


def test_reversed_certified_in_unearned_flags():
    for text in ("I am certified in AWS.", "Licensed as a CCNA engineer.", "I am certified in the A+ exam."):
        report = validate_free_text(text, _CLAIM_MASTER)
        assert "certification_claim" in [f.category for f in report.flags], text


def test_reversed_certified_in_earned_passes():
    for text in ("I am certified in Network+.", "I am certified in CompTIA Network+, and more."):
        report = validate_free_text(text, _CLAIM_MASTER)
        assert report.passed, (text, report.flags)


def test_hyphenated_certified_professional_flags():
    report = validate_free_text("A CompTIA-certified professional.", _CLAIM_MASTER)
    assert [f.category for f in report.flags] == ["certification_claim"]


def test_pursuing_certification_in_passes():
    report = validate_free_text("I am pursuing certification in CompTIA A+.", _CLAIM_MASTER)
    assert report.passed, report.flags


def test_prefix_certified_adjective_unearned_flags():
    report = validate_free_text("Certified AWS practitioner.", _CLAIM_MASTER)
    assert "certification_claim" in [f.category for f in report.flags]


def test_prefix_certified_adjective_earned_passes():
    report = validate_free_text("Certified Network+ technician.", _CLAIM_MASTER)
    assert report.passed, report.flags


def test_real_employer_near_earned_claim_passes():
    report = validate_free_text("I am Network+ certified and worked at Acme Corp.", _CLAIM_MASTER)
    assert report.passed, report.flags


# --- Sales-experience claims (sales job track) -------------------------------

_SALES_MASTER = {
    "summary": "MIS graduate with help desk experience and an ideal mix of skills.",
    "skills": [
        {"name": "Active Directory", "category": "Systems"},
        {"name": "Help desk", "category": "Support"},
        {"name": "Networking", "category": "Networking"},
        {"name": "Python", "category": "Scripting and tools"},
    ],
    "experience": [
        {
            "company": "Acme Corp",
            "title": "Help Desk Technician",
            "bullets": ["Resolved tickets for faculty and students."],
        }
    ],
    "certifications": [],
}


def _sales_content(bullet: str, cover_letter: str = "I would love to join the team.") -> dict:
    return {
        "summary": "MIS graduate with help desk experience.",
        "skill_groups": _skill_groups(Systems=["Active Directory"]),
        "experience": [{"company": "Acme Corp", "title": "Help Desk Technician", "bullets": [bullet]}],
        "cover_letter": cover_letter,
    }


@pytest.mark.parametrize(
    "bullet",
    [
        "Exceeded quota while resolving tickets for faculty and students.",
        "Built a pipeline of faculty and students.",
        "Closed several deals with faculty and students.",
        "Grew revenue by resolving tickets for faculty and students.",
        "Managed a book of business of faculty and students.",
        "Cold-called faculty and students.",
    ],
)
def test_sales_claims_not_in_master_are_flagged(bullet):
    report = validate_tailored_content(_sales_content(bullet), _SALES_MASTER)
    assert not report.passed
    assert [f.category for f in report.flags] == ["sales_claim"]


def test_sales_claim_in_the_cover_letter_is_flagged_too():
    content = _sales_content(
        "Resolved tickets for faculty and students.",
        cover_letter="I am ready to start cold calling on day one.",
    )
    report = validate_tailored_content(content, _SALES_MASTER)
    assert [(f.category, f.field) for f in report.flags] == [("sales_claim", "cover_letter")]


def test_sales_claim_already_in_master_passes():
    master = {
        **_SALES_MASTER,
        "experience": [
            {
                "company": "Acme Corp",
                "title": "Help Desk Technician",
                "bullets": ["Resolved tickets and made cold-calls to renew software licenses."],
            }
        ],
    }
    content = _sales_content("Made cold calls to renew software licenses.")
    assert validate_tailored_content(content, master).passed


def test_ideal_in_master_does_not_allow_deals():
    # "ideal" contains "deal" -- the master's root must start a word.
    report = validate_tailored_content(
        _sales_content("Closed deals with faculty and students."), _SALES_MASTER
    )
    assert [f.category for f in report.flags] == ["sales_claim"]


def test_ordinary_help_desk_text_has_no_sales_claims():
    report = validate_tailored_content(
        _sales_content("Resolved tickets for faculty and students."), _SALES_MASTER
    )
    assert report.passed


def test_sales_claim_in_a_screening_answer_is_flagged():
    report = validate_free_text("I consistently exceeded quota.", _SALES_MASTER, field_name="answer")
    assert [(f.category, f.token) for f in report.flags] == [("sales_claim", "quota")]


def test_screening_answer_without_sales_claims_passes():
    assert validate_free_text("I resolved tickets for faculty and students.", _SALES_MASTER).passed


# --- Trade-experience claims (controls and networks trial) -------------------


@pytest.mark.parametrize(
    "text",
    [
        "I have hands-on experience splicing fiber and wiring control panels.",
        "I spent two summers installing low-voltage cabling.",
        "I pulled network cables across campus.",
        "I am eager to bring my fiber splicing skills to the team.",
        "I am not only a graduate but have wired panels.",
        "I am new to fiber and spent two summers wiring offices.",
        "I am eager to learn fiber splicing and installed structured cabling.",
        "I installed structured cabling.",
        "I am new to HVAC, but I have worked in data centers.",
        "I resolved tickets, and wired offices.",
        "Hands-on experience with electrical work.",
        "I wired panels without supervision.",
    ],
)
def test_invented_trade_experience_is_flagged(text):
    report = validate_free_text(text, _SALES_MASTER)
    assert "trade_claim" in {f.category for f in report.flags}


@pytest.mark.parametrize(
    "text",
    [
        "I am new to fiber work.",
        "While I have not worked with electrical systems, I resolved tickets for faculty.",
        "I haven\u2019t worked in a data center, but I learn quickly.",
        "I have no hands-on experience with HVAC or low-voltage wiring.",
        "Fiber splicing is new to me.",
        "I am eager to learn fiber splicing and cabling.",
        "I'm eager to learn fiber splicing and structured cabling on your team.",
        "Eager to learn fiber splicing and structured cabling.",
        "I am new to fiber and structured cabling.",
        "I would like to bring my networking skills to your data center.",
        "Your team installs fiber, and I would love to help.",
        "The role asks for experience with fiber.",
        "I resolved tickets on wired and wireless networks.",
    ],
)
def test_honest_trade_wording_passes(text):
    assert not [f for f in validate_free_text(text, _SALES_MASTER).flags if f.category == "trade_claim"]


def test_trade_claim_is_checked_in_every_tailored_field():
    content = _sales_content("Resolved tickets and ran fiber.", cover_letter="I spliced fiber.")
    content["summary"] = "MIS graduate with data center experience."
    flags = validate_tailored_content(content, _SALES_MASTER).flags
    assert {(f.field, f.token) for f in flags if f.category == "trade_claim"} == {
        ("summary", "data center"),
        ("experience_bullets:Acme Corp", "fiber"),
        ("cover_letter", "fiber"),
        ("cover_letter", "spliced"),
    }


def test_structured_cabling_in_a_summary():
    content = _sales_content("Resolved tickets for faculty and students.")
    for summary, flagged in [
        ("Eager to learn fiber splicing and structured cabling.", False),
        ("Installed fiber and structured cabling.", True),
    ]:
        content["summary"] = summary
        flags = validate_tailored_content(content, _SALES_MASTER).flags
        assert ("trade_claim" in {f.category for f in flags}) is flagged, summary


def test_trade_term_in_master_is_allowed():
    master = {**_SALES_MASTER, "experience": [
        {"company": "Acme Corp", "title": "Help Desk Technician", "bullets": ["Ran fiber between offices."]}
    ]}
    report = validate_free_text("I ran fiber and wired panels.", master)
    assert [f.token for f in report.flags if f.category == "trade_claim"] == ["wired"]


# --- Skill groups (4-5 labeled categories, no filler) -----------------------


def test_skill_groups_pass_with_valid_categories():
    flags = check_skill_groups(_skill_groups(Systems=["Windows Server"]), MASTER)
    assert flags == []


def test_skill_group_count_out_of_range_is_flagged():
    too_few = [{"label": "Systems", "skills": ["Windows Server"]}]
    flags = check_skill_groups(too_few, MASTER)
    assert any(f.category == "skill_group_count" for f in flags)

    too_many = _skill_groups() + [{"label": "Systems", "skills": []}, {"label": "Systems", "skills": []}]
    flags = check_skill_groups(too_many, MASTER)
    assert any(f.category == "skill_group_count" for f in flags)


def test_skill_group_wrong_label_is_flagged():
    groups = [{"label": "Technical Skills", "skills": ["Windows Server"]}] + _skill_groups()[1:]
    flags = check_skill_groups(groups, MASTER)
    assert any(f.category == "skill_group_label" and f.token == "Technical Skills" for f in flags)


def test_skill_in_wrong_category_group_is_flagged():
    groups = _skill_groups(Networking=["Windows Server"])  # Windows Server is really "Systems"
    flags = check_skill_groups(groups, MASTER)
    assert any(f.category == "skill_group_membership" and f.token == "Windows Server" for f in flags)


def test_filler_skill_is_flagged():
    groups = _skill_groups(Networking=["Networking fundamentals"])
    flags = check_skill_groups(groups, MASTER)
    assert any(f.category == "skill_filler" and f.token == "Networking fundamentals" for f in flags)


def test_fabricated_skill_in_group_still_flagged_as_skill():
    # check_skill_groups itself doesn't flag an unknown skill (that's
    # check_skills_subset's job) -- confirm the combined validator does.
    tailored = {
        "summary": "MIS graduate.",
        "skill_groups": _skill_groups(Systems=["Kubernetes"]),
        "experience": [],
        "cover_letter": "",
    }
    report = validate_tailored_content(tailored, MASTER)
    assert any(f.category == "skill" and f.token == "Kubernetes" for f in report.flags)


def test_unmigrated_master_skills_yield_exactly_one_flag():
    unmigrated = {**MASTER, "skills": ["Windows Server", "Active Directory", "Python", "SQL"]}
    # load_master_resume() normally normalizes string skills to
    # {"name": ..., "category": None} -- simulate that here directly since
    # this test builds the master dict by hand rather than loading YAML.
    unmigrated["skills"] = [{"name": s, "category": None} for s in unmigrated["skills"]]
    flags = check_skill_groups(_skill_groups(), unmigrated)
    assert len(flags) == 1
    assert flags[0].category == "master_data"


# --- Projects (LLM-selected, verbatim bullets only) -------------------------

_PROJECT_MASTER_PROJECTS = [
    {
        "name": "Home IT Lab",
        "bullets": [
            "Built a Windows Server domain controller in Azure.",
            "Created OUs, users and security groups.",
            "Documented each help desk ticket.",
        ],
    },
    {
        "name": "job-agent",
        "bullets": ["Designed a job-search agent built with Claude Code."],
    },
]


def test_project_identity_mismatch_is_flagged():
    tailored_projects = [{"name": "Totally Different Project", "bullets": []}]
    flags = check_project_identity(tailored_projects, _PROJECT_MASTER_PROJECTS)
    assert any(f.category == "project_identity" and f.token == "Totally Different Project" for f in flags)


def test_project_bullet_not_verbatim_is_flagged():
    tailored_projects = [{"name": "Home IT Lab", "bullets": ["Set up a Windows Server domain controller."]}]
    flags = check_project_bullets_verbatim(tailored_projects, _PROJECT_MASTER_PROJECTS)
    assert any(f.category == "project_bullet" for f in flags)


def test_project_bullet_subset_and_reorder_passes():
    tailored_projects = [
        {
            "name": "Home IT Lab",
            "bullets": [
                "Documented each help desk ticket.",
                "Built a Windows Server domain controller in Azure.",
            ],
        }
    ]
    assert check_project_identity(tailored_projects, _PROJECT_MASTER_PROJECTS) == []
    assert check_project_bullets_verbatim(tailored_projects, _PROJECT_MASTER_PROJECTS) == []


def test_project_checks_wired_into_validate_tailored_content():
    master = {**MASTER, "projects": _PROJECT_MASTER_PROJECTS}
    tailored = {
        "summary": "MIS graduate.",
        "skill_groups": _skill_groups(),
        "experience": [],
        "projects": [{"name": "Home IT Lab", "bullets": ["Set up a domain controller from scratch."]}],
        "cover_letter": "",
    }
    report = validate_tailored_content(tailored, master)
    assert any(f.category == "project_bullet" for f in report.flags)
