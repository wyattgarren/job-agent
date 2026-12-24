from __future__ import annotations

from job_agent.llm.base import LLMError, LLMResponse
from job_agent.tailor.tailor import tailor_with_retry

_SKILL_GROUP_LABELS = ["Systems", "Networking", "Scripting and tools", "Support"]


def _skill_groups(**by_label: list[str]) -> list[dict]:
    return [{"label": label, "skills": by_label.get(label, [])} for label in _SKILL_GROUP_LABELS]


MASTER = {
    "contact": {"name": "Wyatt Garren", "email": "w@example.com", "phone": "555", "location": "GA"},
    "summary": "MIS graduate with hands-on IT support experience.",
    "skills": [
        {"name": "Windows Server", "category": "Systems"},
        {"name": "Active Directory", "category": "Support"},
        {"name": "DNS", "category": "Networking"},
        {"name": "Python", "category": "Scripting and tools"},
    ],
    "education": [{"institution": "Georgia College", "degree": "BBA", "field": "MIS", "grad_date": "2026-12"}],
    "experience": [
        {
            "company": "Acme Corp",
            "title": "IT Support Intern",
            "location": "GA",
            "start_date": "2025-05",
            "end_date": "2025-08",
            "bullets": ["Managed network of 200+ devices using Active Directory."],
        }
    ],
    "certifications": [],
    "projects": [
        {
            "name": "Home IT Lab",
            "bullets": ["Built a Windows Server domain controller in Azure."],
        }
    ],
}

GOOD_CONTENT = {
    "summary": "MIS graduate with IT support background.",
    "skill_groups": _skill_groups(Systems=["Windows Server"], Support=["Active Directory"]),
    "experience": [
        {
            "company": "Acme Corp",
            "title": "IT Support Intern",
            "bullets": ["Administered a 200+ device network leveraging Active Directory."],
        }
    ],
    "projects": [{"name": "Home IT Lab", "bullets": ["Built a Windows Server domain controller in Azure."]}],
    "cover_letter": "I managed Active Directory for 200+ devices at Acme Corp.",
}

BAD_CONTENT = {
    "summary": "MIS graduate skilled in Kubernetes.",
    "skill_groups": _skill_groups(Systems=["Kubernetes"]),
    "experience": [{"company": "Acme Corp", "title": "IT Support Intern", "bullets": []}],
    "projects": [],
    "cover_letter": "",
}

BAD_PROJECT_BULLET_CONTENT = {
    **GOOD_CONTENT,
    "projects": [{"name": "Home IT Lab", "bullets": ["Set up a domain controller from scratch."]}],
}


class FakeLLMClient:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []

    def complete(self, prompt, *, system=None, response_schema=None, timeout_s=120):
        self.calls.append(prompt)
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return LLMResponse(text="", parsed=item, raw={}, model="test", cost_info=None)


def test_tailor_passes_on_first_attempt():
    llm = FakeLLMClient([GOOD_CONTENT])
    result = tailor_with_retry(llm, MASTER, "IT Support Technician", "GitLab", "Help desk role.")
    assert result.attempts == 1
    assert result.report.passed
    assert result.content == GOOD_CONTENT
    assert len(llm.calls) == 1


def test_tailor_retries_once_then_succeeds():
    llm = FakeLLMClient([BAD_CONTENT, GOOD_CONTENT])
    result = tailor_with_retry(llm, MASTER, "IT Support Technician", "GitLab", "Help desk role.")
    assert result.attempts == 2
    assert result.report.passed
    assert len(llm.calls) == 2
    assert "Kubernetes" in llm.calls[1]  # correction prompt names the offending item


def test_tailor_fails_after_two_bad_attempts():
    llm = FakeLLMClient([BAD_CONTENT, BAD_CONTENT])
    result = tailor_with_retry(llm, MASTER, "IT Support Technician", "GitLab", "Help desk role.")
    assert result.attempts == 2
    assert not result.report.passed
    assert len(llm.calls) == 2


def test_tailor_handles_llm_error():
    llm = FakeLLMClient([LLMError("boom")])
    result = tailor_with_retry(llm, MASTER, "IT Support Technician", "GitLab", "Help desk role.")
    assert result.content is None
    assert result.report is None


def test_correction_prompt_includes_previous_answer_and_specific_flags():
    llm = FakeLLMClient([BAD_CONTENT, GOOD_CONTENT])
    tailor_with_retry(llm, MASTER, "IT Support Technician", "GitLab", "Help desk role.")
    retry = llm.calls[1]
    assert "YOUR PREVIOUS ANSWER" in retry
    assert "MIS graduate skilled in Kubernetes." in retry
    assert "'Kubernetes' in skills" in retry
    assert "ONLY those items fixed" in retry


def test_non_verbatim_project_bullet_triggers_one_correction_retry():
    llm = FakeLLMClient([BAD_PROJECT_BULLET_CONTENT, GOOD_CONTENT])
    result = tailor_with_retry(llm, MASTER, "IT Support Technician", "GitLab", "Help desk role.")
    assert result.attempts == 2
    assert result.report.passed
    retry = llm.calls[1]
    assert "project_bullets:Home IT Lab" in retry
    assert "copy it exactly, word for word" in retry.lower() or "copy it exactly, word for word" in retry


def test_requisition_id_is_dropped_from_prompt_title_but_still_allowed():
    from job_agent.tailor.tailor import clean_job_title

    assert clean_job_title("AI & Technology Support Intern (Job 1552)") == "AI & Technology Support Intern"
    assert clean_job_title("IT Specialist (Applications Software)") == "IT Specialist (Applications Software)"

    content = {**GOOD_CONTENT, "cover_letter": "I'm applying for the IT Support Technician (Job 1552) role."}
    llm = FakeLLMClient([content])
    result = tailor_with_retry(llm, MASTER, "IT Support Technician (Job 1552)", "GitLab", "Help desk role.")
    assert "JOB TITLE: IT Support Technician\n" in llm.calls[0]
    assert result.report.passed, result.report.flags


def test_prompt_contains_new_guidance_sections():
    from job_agent.tailor.tailor import build_tailor_prompt

    prompt = build_tailor_prompt(MASTER, "IT Support Technician", "GitLab", "Help desk role.")
    assert "Target only the ONE role" in prompt
    assert "skill_groups" in prompt
    assert "Return `projects`" in prompt
    assert "no sign-off" in prompt or "no greeting line" in prompt
