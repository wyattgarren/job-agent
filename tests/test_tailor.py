from __future__ import annotations

from job_agent.llm.base import LLMError, LLMResponse
from job_agent.tailor.tailor import draft_screening_answer, tailor_with_retry

MASTER = {
    "contact": {"name": "Wyatt Garren", "email": "w@example.com", "phone": "555", "location": "GA"},
    "summary": "MIS graduate with hands-on IT support experience.",
    "skills": ["Windows Server", "Active Directory", "Python"],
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
    "projects": [],
}

GOOD_CONTENT = {
    "summary": "MIS graduate with IT support background.",
    "skills": ["Active Directory", "Windows Server"],
    "experience": [
        {
            "company": "Acme Corp",
            "title": "IT Support Intern",
            "bullets": ["Administered a 200+ device network leveraging Active Directory."],
        }
    ],
    "cover_letter": "I managed Active Directory for 200+ devices at Acme Corp.",
}

BAD_CONTENT = {
    "summary": "MIS graduate skilled in Kubernetes.",
    "skills": ["Kubernetes"],
    "experience": [{"company": "Acme Corp", "title": "IT Support Intern", "bullets": []}],
    "cover_letter": "",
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


def test_draft_screening_answer_passes():
    llm = FakeLLMClient([{"answer": "I worked with Active Directory at Acme Corp."}])
    result = draft_screening_answer(llm, MASTER, "What relevant experience do you have?")
    assert result.report.passed
    assert "Active Directory" in result.content["answer"]


def test_draft_screening_answer_retries_on_fabrication():
    llm = FakeLLMClient(
        [{"answer": "I have 5 years with Kubernetes."}, {"answer": "I worked with Active Directory."}]
    )
    result = draft_screening_answer(llm, MASTER, "What relevant experience do you have?")
    assert result.report.passed
    assert len(llm.calls) == 2


def test_draft_screening_answer_unwraps_json_wrapped_response():
    # Regression: a real DLH prefill run saved an answer that was
    # literally the string '{"screening_answer": "..."}' instead of
    # plain text -- the LLM nested its answer in an extra JSON layer.
    llm = FakeLLMClient(
        [{"answer": '{"screening_answer": "I worked with Active Directory at Acme Corp."}'}]
    )
    result = draft_screening_answer(llm, MASTER, "What relevant experience do you have?")
    assert result.report.passed
    assert result.content["answer"] == "I worked with Active Directory at Acme Corp."
    assert len(llm.calls) == 1  # unwrapped cleanly, no retry needed


def test_draft_screening_answer_rejects_answer_that_is_still_json_after_unwrap():
    # If unwrapping doesn't produce a single plain string (e.g. multiple
    # keys, or nested further), the validator backstop must still catch
    # it and force a retry rather than silently saving malformed JSON.
    llm = FakeLLMClient(
        [
            {"answer": '{"question": "x", "screening_answer": "y"}'},
            {"answer": "I worked with Active Directory at Acme Corp."},
        ]
    )
    result = draft_screening_answer(llm, MASTER, "What relevant experience do you have?")
    assert result.report.passed
    assert len(llm.calls) == 2
    assert result.content["answer"] == "I worked with Active Directory at Acme Corp."


def test_correction_prompt_includes_previous_answer_and_specific_flags():
    llm = FakeLLMClient([BAD_CONTENT, GOOD_CONTENT])
    tailor_with_retry(llm, MASTER, "IT Support Technician", "GitLab", "Help desk role.")
    retry = llm.calls[1]
    assert "YOUR PREVIOUS ANSWER" in retry
    assert "MIS graduate skilled in Kubernetes." in retry
    assert "'Kubernetes' in skills" in retry
    assert "ONLY those items fixed" in retry


def test_requisition_id_is_dropped_from_prompt_title_but_still_allowed():
    from job_agent.tailor.tailor import clean_job_title

    assert clean_job_title("AI & Technology Support Intern (Job 1552)") == "AI & Technology Support Intern"
    assert clean_job_title("IT Specialist (Applications Software)") == "IT Specialist (Applications Software)"

    content = {**GOOD_CONTENT, "cover_letter": "I'm applying for the IT Support Technician (Job 1552) role."}
    llm = FakeLLMClient([content])
    result = tailor_with_retry(llm, MASTER, "IT Support Technician (Job 1552)", "GitLab", "Help desk role.")
    assert "JOB TITLE: IT Support Technician\n" in llm.calls[0]
    assert result.report.passed, result.report.flags
